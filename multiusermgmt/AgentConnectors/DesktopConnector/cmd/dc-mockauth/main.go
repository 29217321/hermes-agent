// Command dc-mockauth is a stand-in for the AgentService sign-in API
// (https://cloudtools.ltd/AgentService), for testing the desktop client's
// login and the server's user verification without a real account.
//
//	dc-mockauth -listen 127.0.0.1:18080 -user 'alice@example.com:secret:7c2106a6-41fa-47df-b5c9-40a44f0663b4:Alice'
package main

import (
	"flag"
	"fmt"
	"log"
	"net/http"
	"strings"
	"time"

	"desktopconnector/internal/platform"
)

type users []platform.MockUser

func (u *users) String() string { return fmt.Sprint(len(*u)) }
func (u *users) Set(v string) error {
	p := strings.SplitN(v, ":", 4)
	if len(p) < 3 {
		return fmt.Errorf("want email:password:uuid[:display name]")
	}
	mu := platform.MockUser{Email: p[0], Password: p[1], ID: p[2]}
	if len(p) == 4 {
		mu.DisplayName = p[3]
	}
	*u = append(*u, mu)
	return nil
}

func main() {
	listen := flag.String("listen", "127.0.0.1:18080", "listen address")
	ttl := flag.Duration("access-ttl", 15*time.Minute, "access token lifetime")
	var us users
	flag.Var(&us, "user", "user as email:password:uuid[:display name] (repeatable)")
	flag.Parse()
	if len(us) == 0 {
		us = users{{Email: "demo@example.com", Password: "demo-password", ID: "7c2106a6-41fa-47df-b5c9-40a44f0663b4", DisplayName: "Demo"}}
	}
	m := platform.NewMock(us...)
	m.AccessTTL = *ttl
	log.Printf("mock AgentService on http://%s (%d users, access tokens %s)", *listen, len(us), *ttl)
	h := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		log.Printf("%s %s", r.Method, r.URL.Path)
		m.ServeHTTP(w, r)
	})
	log.Fatal(http.ListenAndServe(*listen, h))
}
