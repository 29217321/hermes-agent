package platform

import (
	"context"
	"errors"
	"net/http/httptest"
	"testing"
)

const uid = "7c2106a6-41fa-47df-b5c9-40a44f0663b4"

func TestVerifyAndMockLogin(t *testing.T) {
	m := NewMock(MockUser{ID: uid, Email: "a@example.com", Password: "pw", DisplayName: "A"},
		MockUser{ID: "11111111-2222-4333-8444-555555555555", Email: "u@example.com", Password: "pw", Unverified: true})
	srv := httptest.NewServer(m)
	defer srv.Close()
	v := New(srv.URL + "/AgentService/")
	ctx := context.Background()

	lr, err := v.Login(ctx, "a@example.com", "pw")
	if err != nil || lr.RefreshToken == "" || lr.User.ID != uid || lr.ExpiresIn != 900 {
		t.Fatalf("login: %+v %v", lr, err)
	}
	acct, err := v.Verify(ctx, uid, lr.AccessToken)
	if err != nil || acct.UserID != uid || acct.DisplayName != "A" {
		t.Fatalf("verify: %+v %v", acct, err)
	}
	if _, err := v.Verify(ctx, "7C2106A6-41FA-47DF-B5C9-40A44F0663B4", lr.AccessToken); err != nil {
		t.Fatalf("case-insensitive user id: %v", err)
	}
	if _, err := v.Verify(ctx, "11111111-2222-4333-8444-555555555555", lr.AccessToken); !errors.Is(err, ErrMismatch) {
		t.Fatalf("other user: %v", err)
	}
	if _, err := v.Verify(ctx, uid, "bogus"); !errors.Is(err, ErrRejected) {
		t.Fatalf("bogus token: %v", err)
	}
	rr, err := v.Refresh(ctx, lr.RefreshToken)
	if err != nil || rr.AccessToken == "" || rr.RefreshToken != "" {
		t.Fatalf("refresh: %+v %v", rr, err)
	}

	var ae *APIError
	if _, err := v.Login(ctx, "a@example.com", "wrong"); !errors.As(err, &ae) || ae.Status != 401 || ae.Code != "invalid_credentials" {
		t.Fatalf("wrong password: %v", err)
	}
	if _, err := v.Login(ctx, "u@example.com", "pw"); !errors.As(err, &ae) || ae.Status != 403 || ae.Code != "email_not_verified" {
		t.Fatalf("unverified: %v", err)
	}
	if _, err := v.Login(ctx, "not-an-email", "pw"); !errors.As(err, &ae) || ae.Status != 422 {
		t.Fatalf("bad email: %v", err)
	}
	for i := 0; i < 4; i++ {
		v.Login(ctx, "a@example.com", "wrong")
	}
	if _, err := v.Login(ctx, "a@example.com", "pw"); !errors.As(err, &ae) || ae.Status != 429 || ae.Code != "account_locked" {
		t.Fatalf("lockout after 5 failures: %v", err)
	}

	if _, err := New("http://127.0.0.1:1").Verify(ctx, uid, "x"); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("unreachable platform: %v", err)
	}
	if a, err := (&Verifier{Trust: true}).Verify(ctx, uid, ""); err != nil || a.UserID != uid {
		t.Fatalf("trust mode: %v", err)
	}
}
