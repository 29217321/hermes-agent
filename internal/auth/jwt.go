// Package auth implements the short-lived user authorization token: a JWT
// signed with ES256 (ECDSA P-256 + SHA-256). Only ES256 is accepted, so
// "alg":"none" and algorithm-confusion tokens are rejected.
package auth

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"math/big"
	"os"
	"strings"
	"time"
)

// Audience is the required "aud" claim.
const Audience = "dcp"

// Claims of a DCP token.
type Claims struct {
	Issuer    string `json:"iss,omitempty"`
	Subject   string `json:"sub"` // user
	Audience  any    `json:"aud"` // "dcp" or ["dcp", ...]
	Device    string `json:"dev"` // device id the token is bound to
	IssuedAt  int64  `json:"iat"`
	NotBefore int64  `json:"nbf,omitempty"`
	Expires   int64  `json:"exp"`
	ID        string `json:"jti,omitempty"`
}

var b64 = base64.RawURLEncoding

// ErrInvalidToken wraps every verification failure.
var ErrInvalidToken = errors.New("invalid token")

// Sign creates a token.
func Sign(key *ecdsa.PrivateKey, c Claims) (string, error) {
	if key.Curve != elliptic.P256() {
		return "", errors.New("auth: signing key must be P-256")
	}
	hdr, _ := json.Marshal(map[string]string{"alg": "ES256", "typ": "JWT"})
	body, err := json.Marshal(c)
	if err != nil {
		return "", err
	}
	input := b64.EncodeToString(hdr) + "." + b64.EncodeToString(body)
	h := sha256.Sum256([]byte(input))
	r, s, err := ecdsa.Sign(rand.Reader, key, h[:])
	if err != nil {
		return "", err
	}
	sig := make([]byte, 64)
	r.FillBytes(sig[:32])
	s.FillBytes(sig[32:])
	return input + "." + b64.EncodeToString(sig), nil
}

// Verifier checks tokens.
type Verifier struct {
	Key    *ecdsa.PublicKey
	Issuer string        // required "iss" if non-empty
	MaxTTL time.Duration // exp - iat must not exceed this
	Skew   time.Duration // allowed clock skew
	Now    func() time.Time
}

func (v *Verifier) now() time.Time {
	if v.Now != nil {
		return v.Now()
	}
	return time.Now()
}

func fail(format string, args ...any) error {
	return fmt.Errorf("%w: %s", ErrInvalidToken, fmt.Sprintf(format, args...))
}

// Verify validates signature and claims.
func (v *Verifier) Verify(token string) (*Claims, error) {
	if len(token) > 8192 {
		return nil, fail("too long")
	}
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return nil, fail("malformed")
	}
	hdrRaw, err := b64.DecodeString(parts[0])
	if err != nil {
		return nil, fail("bad header encoding")
	}
	var hdr struct {
		Alg  string `json:"alg"`
		Typ  string `json:"typ"`
		Crit any    `json:"crit"`
	}
	if err := json.Unmarshal(hdrRaw, &hdr); err != nil {
		return nil, fail("bad header")
	}
	if hdr.Alg != "ES256" {
		return nil, fail("unsupported alg %q", hdr.Alg)
	}
	if hdr.Crit != nil {
		return nil, fail("crit header not supported")
	}
	sig, err := b64.DecodeString(parts[2])
	if err != nil || len(sig) != 64 {
		return nil, fail("bad signature encoding")
	}
	h := sha256.Sum256([]byte(parts[0] + "." + parts[1]))
	r := new(big.Int).SetBytes(sig[:32])
	s := new(big.Int).SetBytes(sig[32:])
	if !ecdsa.Verify(v.Key, h[:], r, s) {
		return nil, fail("signature mismatch")
	}
	body, err := b64.DecodeString(parts[1])
	if err != nil {
		return nil, fail("bad payload encoding")
	}
	var c Claims
	if err := json.Unmarshal(body, &c); err != nil {
		return nil, fail("bad payload")
	}
	if !hasAudience(c.Audience, Audience) {
		return nil, fail("audience mismatch")
	}
	if v.Issuer != "" && c.Issuer != v.Issuer {
		return nil, fail("issuer mismatch")
	}
	if c.Subject == "" || c.Device == "" {
		return nil, fail("missing sub or dev")
	}
	if c.Expires == 0 || c.IssuedAt == 0 {
		return nil, fail("missing exp or iat")
	}
	now := v.now()
	if now.After(time.Unix(c.Expires, 0).Add(v.Skew)) {
		return nil, fail("expired")
	}
	if c.NotBefore != 0 && now.Add(v.Skew).Before(time.Unix(c.NotBefore, 0)) {
		return nil, fail("not yet valid")
	}
	if now.Add(v.Skew).Before(time.Unix(c.IssuedAt, 0)) {
		return nil, fail("issued in the future")
	}
	if v.MaxTTL > 0 && time.Duration(c.Expires-c.IssuedAt)*time.Second > v.MaxTTL {
		return nil, fail("lifetime exceeds %s", v.MaxTTL)
	}
	return &c, nil
}

func hasAudience(aud any, want string) bool {
	switch a := aud.(type) {
	case string:
		return a == want
	case []any:
		for _, x := range a {
			if s, ok := x.(string); ok && s == want {
				return true
			}
		}
	}
	return false
}

// GenerateKey creates a P-256 signing key.
func GenerateKey() (*ecdsa.PrivateKey, error) {
	return ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
}

// WriteKeyPair writes the private key (PKCS#8, 0600) and public key (PKIX).
func WriteKeyPair(key *ecdsa.PrivateKey, privPath, pubPath string) error {
	der, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return err
	}
	if err := writeExclusive(privPath, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}), 0o600); err != nil {
		return err
	}
	pubDer, err := x509.MarshalPKIXPublicKey(&key.PublicKey)
	if err != nil {
		return err
	}
	return writeExclusive(pubPath, pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: pubDer}), 0o644)
}

func writeExclusive(path string, data []byte, mode os.FileMode) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, mode)
	if err != nil {
		return err
	}
	if _, err := f.Write(data); err != nil {
		f.Close()
		return err
	}
	return f.Close()
}

// LoadPrivateKey reads a PKCS#8 or SEC1 PEM P-256 key.
func LoadPrivateKey(path string) (*ecdsa.PrivateKey, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	blk, _ := pem.Decode(data)
	if blk == nil {
		return nil, fmt.Errorf("%s: no PEM block", path)
	}
	switch blk.Type {
	case "PRIVATE KEY":
		k, err := x509.ParsePKCS8PrivateKey(blk.Bytes)
		if err != nil {
			return nil, err
		}
		if ek, ok := k.(*ecdsa.PrivateKey); ok {
			return ek, nil
		}
		return nil, fmt.Errorf("%s: not an ECDSA key", path)
	case "EC PRIVATE KEY":
		return x509.ParseECPrivateKey(blk.Bytes)
	}
	return nil, fmt.Errorf("%s: unexpected PEM type %q", path, blk.Type)
}

// LoadPublicKey reads a PKIX PEM P-256 public key.
func LoadPublicKey(path string) (*ecdsa.PublicKey, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	blk, _ := pem.Decode(data)
	if blk == nil || blk.Type != "PUBLIC KEY" {
		return nil, fmt.Errorf("%s: no PUBLIC KEY PEM block", path)
	}
	k, err := x509.ParsePKIXPublicKey(blk.Bytes)
	if err != nil {
		return nil, err
	}
	ek, ok := k.(*ecdsa.PublicKey)
	if !ok || ek.Curve != elliptic.P256() {
		return nil, fmt.Errorf("%s: not a P-256 public key", path)
	}
	return ek, nil
}
