// Package platform verifies agent-platform sign-ins. A client that signed in
// to AgentService sends its user id and access token; the server asks
// AgentService who the token belongs to (GET {base}/api/account) and only then
// uses the user id, so a client cannot claim somebody else's data directory.
// Tokens are never logged or stored.
package platform

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// DefaultBaseURL is the production AgentService.
const DefaultBaseURL = "https://cloudtools.ltd/AgentService"

var (
	// ErrRejected: the platform says the token is not valid (HTTP 401/403).
	ErrRejected = errors.New("platform rejected the access token")
	// ErrMismatch: the token belongs to a different user than claimed.
	ErrMismatch = errors.New("access token belongs to another user")
	// ErrUnavailable: the platform could not be asked (network, 5xx, bad reply).
	ErrUnavailable = errors.New("platform unavailable")
)

// Account is the verified identity.
type Account struct {
	UserID      string `json:"user_id"`
	Email       string `json:"email"`
	DisplayName string `json:"display_name"`
}

// Verifier asks AgentService about access tokens.
type Verifier struct {
	BaseURL string
	Client  *http.Client
	// Trust skips the platform call and accepts the claimed user id. Testing only.
	Trust bool
}

// New returns a verifier with a 10 s timeout.
func New(baseURL string) *Verifier {
	return &Verifier{BaseURL: strings.TrimRight(baseURL, "/"), Client: &http.Client{Timeout: 10 * time.Second}}
}

// Verify returns the account the access token belongs to. claimedUserID, if
// non-empty, must match it (case-insensitively).
func (v *Verifier) Verify(ctx context.Context, claimedUserID, accessToken string) (*Account, error) {
	if v.Trust {
		return &Account{UserID: claimedUserID}, nil
	}
	if accessToken == "" {
		return nil, fmt.Errorf("%w: no access token", ErrRejected)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, v.BaseURL+"/api/account", nil)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrUnavailable, err)
	}
	req.Header.Set("Authorization", "Bearer "+accessToken)
	req.Header.Set("Accept", "application/json")
	resp, err := v.Client.Do(req)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrUnavailable, err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	switch {
	case resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusForbidden:
		return nil, fmt.Errorf("%w (HTTP %d%s)", ErrRejected, resp.StatusCode, errorCode(body))
	case resp.StatusCode != http.StatusOK:
		return nil, fmt.Errorf("%w: HTTP %d%s", ErrUnavailable, resp.StatusCode, errorCode(body))
	}
	var a Account
	if err := json.Unmarshal(body, &a); err != nil || a.UserID == "" {
		return nil, fmt.Errorf("%w: unexpected account reply", ErrUnavailable)
	}
	if claimedUserID != "" && !strings.EqualFold(a.UserID, claimedUserID) {
		return nil, ErrMismatch
	}
	return &a, nil
}

// errorCode extracts detail.code from the platform error format, if present.
func errorCode(body []byte) string {
	var e struct {
		Detail struct {
			Code string `json:"code"`
		} `json:"detail"`
	}
	if json.Unmarshal(body, &e) == nil && e.Detail.Code != "" {
		return ", " + e.Detail.Code
	}
	return ""
}
