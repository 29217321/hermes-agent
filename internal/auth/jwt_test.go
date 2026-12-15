package auth

import (
	"encoding/base64"
	"errors"
	"strings"
	"testing"
	"time"
)

func TestSignVerify(t *testing.T) {
	key, err := GenerateKey()
	if err != nil {
		t.Fatal(err)
	}
	other, _ := GenerateKey()
	now := time.Unix(1_800_000_000, 0)
	v := &Verifier{Key: &key.PublicKey, Issuer: "dc", MaxTTL: 12 * time.Hour, Skew: time.Minute, Now: func() time.Time { return now }}
	good := Claims{Issuer: "dc", Subject: "alice", Audience: Audience, Device: "dev1", IssuedAt: now.Unix(), Expires: now.Add(time.Hour).Unix()}

	tok, err := Sign(key, good)
	if err != nil {
		t.Fatal(err)
	}
	c, err := v.Verify(tok)
	if err != nil || c.Subject != "alice" || c.Device != "dev1" {
		t.Fatalf("Verify good: %+v %v", c, err)
	}

	mut := func(f func(*Claims)) string {
		cc := good
		f(&cc)
		s, err := Sign(key, cc)
		if err != nil {
			t.Fatal(err)
		}
		return s
	}
	bad := map[string]string{
		"expired": mut(func(c *Claims) {
			c.IssuedAt = now.Add(-3 * time.Hour).Unix()
			c.Expires = now.Add(-2 * time.Hour).Unix()
		}),
		"future iat": mut(func(c *Claims) { c.IssuedAt = now.Add(time.Hour).Unix(); c.Expires = now.Add(2 * time.Hour).Unix() }),
		"nbf":        mut(func(c *Claims) { c.NotBefore = now.Add(time.Hour).Unix() }),
		"too long":   mut(func(c *Claims) { c.Expires = now.Add(48 * time.Hour).Unix() }),
		"wrong aud":  mut(func(c *Claims) { c.Audience = "other" }),
		"wrong iss":  mut(func(c *Claims) { c.Issuer = "evil" }),
		"no device":  mut(func(c *Claims) { c.Device = "" }),
		"no exp":     mut(func(c *Claims) { c.Expires = 0 }),
		"garbage":    "abc",
		"other key":  func() string { s, _ := Sign(other, good); return s }(),
		"alg none":   b64.EncodeToString([]byte(`{"alg":"none"}`)) + "." + strings.Split(tok, ".")[1] + ".",
		"alg HS256":  base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"HS256"}`)) + "." + strings.Split(tok, ".")[1] + "." + strings.Split(tok, ".")[2],
		"tampered":   strings.Split(tok, ".")[0] + "." + b64.EncodeToString([]byte(`{"sub":"mallory","aud":"dcp","dev":"dev1","iat":1800000000,"exp":1800003600,"iss":"dc"}`)) + "." + strings.Split(tok, ".")[2],
	}
	for name, tk := range bad {
		if _, err := v.Verify(tk); !errors.Is(err, ErrInvalidToken) {
			t.Errorf("%s: err = %v, want ErrInvalidToken", name, err)
		}
	}
	// array audience is accepted
	if _, err := v.Verify(mut(func(c *Claims) { c.Audience = []string{"x", Audience} })); err != nil {
		t.Errorf("array aud: %v", err)
	}
}
