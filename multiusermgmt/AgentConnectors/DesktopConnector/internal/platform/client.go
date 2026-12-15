package platform

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
)

// LoginResult is the desktop login reply of AgentService.
type LoginResult struct {
	AccessToken  string `json:"access_token"`
	ExpiresIn    int    `json:"expires_in"`
	RefreshToken string `json:"refresh_token"`
	User         struct {
		ID          string `json:"id"`
		Email       string `json:"email"`
		DisplayName string `json:"display_name"`
	} `json:"user"`
}

// APIError is the platform error format {"detail":{"code","message","fields"}}.
type APIError struct {
	Status  int
	Code    string
	Message string
}

func (e *APIError) Error() string { return fmt.Sprintf("HTTP %d %s: %s", e.Status, e.Code, e.Message) }

// Login signs in like the desktop client does (used by dc-testagent and tests).
func (v *Verifier) Login(ctx context.Context, email, password string) (*LoginResult, error) {
	return v.post(ctx, "/api/auth/login", map[string]string{"email": email, "password": password, "client": "desktop"})
}

// Refresh exchanges a refresh token for a new access token.
func (v *Verifier) Refresh(ctx context.Context, refreshToken string) (*LoginResult, error) {
	return v.post(ctx, "/api/auth/refresh", map[string]string{"refresh_token": refreshToken})
}

func (v *Verifier) post(ctx context.Context, path string, body any) (*LoginResult, error) {
	b, _ := json.Marshal(body)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, v.BaseURL+path, bytes.NewReader(b))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json; charset=utf-8")
	resp, err := v.Client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	if resp.StatusCode != http.StatusOK {
		e := &APIError{Status: resp.StatusCode}
		var d struct {
			Detail struct {
				Code    string `json:"code"`
				Message string `json:"message"`
			} `json:"detail"`
		}
		if json.Unmarshal(data, &d) == nil {
			e.Code, e.Message = d.Detail.Code, d.Detail.Message
		}
		return nil, e
	}
	var r LoginResult
	return &r, json.Unmarshal(data, &r)
}
