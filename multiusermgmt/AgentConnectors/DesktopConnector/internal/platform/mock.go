package platform

import (
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"strings"
	"sync"
	"time"
)

// MockUser is a user of the mock AgentService.
type MockUser struct {
	ID          string
	Email       string
	Password    string
	DisplayName string
	Unverified  bool
	Disabled    bool
}

// Mock implements the AgentService sign-in endpoints of the desktop-client
// design (login, refresh, logout, account) for tests:
//
//	POST /api/auth/login    {"email","password","client":"desktop"}
//	POST /api/auth/refresh  {"refresh_token"}
//	POST /api/auth/logout   {"refresh_token"}   -> 204
//	GET  /api/account       Authorization: Bearer <access_token>
//
// Errors use {"detail":{"code","message","fields"}}. Five wrong passwords in a
// row lock the account (429 account_locked).
type Mock struct {
	AccessTTL  time.Duration
	RefreshTTL time.Duration

	mu       sync.Mutex
	users    map[string]*MockUser // by lower-case email
	sessions map[string]*mockSession
	access   map[string]*mockAccess
	failures map[string]int
	locked   map[string]time.Time
	Logins   int // successful logins (for tests)
}

type mockSession struct {
	user    *MockUser
	expires time.Time
}

type mockAccess struct {
	refresh string
	expires time.Time
}

// NewMock returns a mock with the given users.
func NewMock(users ...MockUser) *Mock {
	m := &Mock{AccessTTL: 15 * time.Minute, RefreshTTL: 30 * 24 * time.Hour, users: map[string]*MockUser{},
		sessions: map[string]*mockSession{}, access: map[string]*mockAccess{}, failures: map[string]int{}, locked: map[string]time.Time{}}
	for i := range users {
		u := users[i]
		m.users[strings.ToLower(u.Email)] = &u
	}
	return m
}

func token(n int) string {
	b := make([]byte, n)
	rand.Read(b)
	return base64.RawURLEncoding.EncodeToString(b)
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(v)
}

func fail(w http.ResponseWriter, status int, code, msg string, fields ...string) {
	d := map[string]any{"code": code, "message": msg}
	if len(fields) > 0 {
		d["fields"] = fields
	}
	writeJSON(w, status, map[string]any{"detail": d})
}

func (m *Mock) issueAccess(refresh string) (string, *mockAccess) {
	t := "mock." + token(24)
	a := &mockAccess{refresh: refresh, expires: time.Now().Add(m.AccessTTL)}
	m.access[t] = a
	return t, a
}

func userJSON(u *MockUser) map[string]any {
	return map[string]any{"id": u.ID, "email": u.Email, "display_name": u.DisplayName}
}

// RevokeAccessTokens invalidates all access tokens (tests: simulate expiry).
func (m *Mock) RevokeAccessTokens() {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.access = map[string]*mockAccess{}
}

// ServeHTTP routes the endpoints. Any path prefix (e.g. /AgentService) is accepted.
func (m *Mock) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	p := r.URL.Path
	switch {
	case r.Method == http.MethodPost && strings.HasSuffix(p, "/api/auth/login"):
		m.login(w, r)
	case r.Method == http.MethodPost && strings.HasSuffix(p, "/api/auth/refresh"):
		m.refresh(w, r)
	case r.Method == http.MethodPost && strings.HasSuffix(p, "/api/auth/logout"):
		m.logout(w, r)
	case r.Method == http.MethodGet && strings.HasSuffix(p, "/api/account"):
		m.account(w, r)
	default:
		fail(w, http.StatusNotFound, "not_found", "接口不存在")
	}
}

func (m *Mock) login(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Email    string `json:"email"`
		Password string `json:"password"`
		Client   string `json:"client"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		fail(w, 422, "invalid_request", "请求格式不正确")
		return
	}
	if !strings.Contains(req.Email, "@") {
		fail(w, 422, "invalid_request", "邮箱格式不正确", "email")
		return
	}
	key := strings.ToLower(req.Email)
	m.mu.Lock()
	defer m.mu.Unlock()
	if until, ok := m.locked[key]; ok && time.Now().Before(until) {
		fail(w, 429, "account_locked", "密码错误次数过多，账户已锁定 15 分钟，请稍后再试")
		return
	}
	u := m.users[key]
	if u == nil || u.Password != req.Password {
		m.failures[key]++
		if m.failures[key] >= 5 {
			m.locked[key] = time.Now().Add(15 * time.Minute)
			m.failures[key] = 0
			fail(w, 429, "account_locked", "密码错误次数过多，账户已锁定 15 分钟，请稍后再试")
			return
		}
		fail(w, 401, "invalid_credentials", "邮箱或密码不正确")
		return
	}
	m.failures[key] = 0
	if u.Unverified {
		fail(w, 403, "email_not_verified", "邮箱尚未验证，请先在网页完成注册验证")
		return
	}
	if u.Disabled {
		fail(w, 403, "account_disabled", "账户已停用")
		return
	}
	refresh := token(32)
	m.sessions[refresh] = &mockSession{user: u, expires: time.Now().Add(m.RefreshTTL)}
	at, _ := m.issueAccess(refresh)
	m.Logins++
	resp := map[string]any{"access_token": at, "token_type": "bearer", "expires_in": int(m.AccessTTL.Seconds()), "user": userJSON(u)}
	if req.Client == "desktop" {
		resp["refresh_token"] = refresh
		resp["refresh_expires_in"] = int(m.RefreshTTL.Seconds())
	} else {
		http.SetCookie(w, &http.Cookie{Name: "refresh_token", Value: refresh, HttpOnly: true})
	}
	writeJSON(w, http.StatusOK, resp)
}

func (m *Mock) refresh(w http.ResponseWriter, r *http.Request) {
	var req struct {
		RefreshToken string `json:"refresh_token"`
	}
	json.NewDecoder(r.Body).Decode(&req)
	m.mu.Lock()
	defer m.mu.Unlock()
	s := m.sessions[req.RefreshToken]
	if s == nil || time.Now().After(s.expires) || s.user.Disabled {
		fail(w, 401, "no_session", "登录已失效，请重新登录")
		return
	}
	at, _ := m.issueAccess(req.RefreshToken)
	writeJSON(w, http.StatusOK, map[string]any{"access_token": at, "token_type": "bearer", "expires_in": int(m.AccessTTL.Seconds()), "user": userJSON(s.user)})
}

func (m *Mock) logout(w http.ResponseWriter, r *http.Request) {
	var req struct {
		RefreshToken string `json:"refresh_token"`
	}
	json.NewDecoder(r.Body).Decode(&req)
	m.mu.Lock()
	defer m.mu.Unlock()
	delete(m.sessions, req.RefreshToken)
	for t, a := range m.access {
		if a.refresh == req.RefreshToken {
			delete(m.access, t)
		}
	}
	w.WriteHeader(http.StatusNoContent)
}

func (m *Mock) account(w http.ResponseWriter, r *http.Request) {
	t, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
	m.mu.Lock()
	defer m.mu.Unlock()
	a := m.access[t]
	if !ok || a == nil || time.Now().After(a.expires) {
		fail(w, 401, "not_authenticated", "请先登录")
		return
	}
	s := m.sessions[a.refresh]
	if s == nil {
		fail(w, 401, "not_authenticated", "请先登录")
		return
	}
	u := s.user
	writeJSON(w, http.StatusOK, map[string]any{"user_id": u.ID, "email": u.Email, "email_verified": !u.Unverified,
		"has_password": true, "display_name": u.DisplayName, "balance_cents": 10000, "currency": "CNY",
		"created_at": "2026-01-01T00:00:00+08:00", "identities": []any{}})
}
