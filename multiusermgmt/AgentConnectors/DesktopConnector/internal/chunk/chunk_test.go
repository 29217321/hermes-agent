package chunk

import (
	"testing"
	"time"
)

func TestAdapts(t *testing.T) {
	c := New(nil)
	if c.Size() != Initial {
		t.Fatalf("initial = %d", c.Size())
	}
	for i := 0; i < 20; i++ {
		c.Observe(c.Size(), 10*time.Millisecond)
	}
	if c.Size() != Max {
		t.Fatalf("fast path: size = %d, want %d", c.Size(), Max)
	}
	for i := 0; i < 40; i++ {
		c.Observe(c.Size(), 3*time.Second)
	}
	if c.Size() != Min {
		t.Fatalf("slow path: size = %d, want %d", c.Size(), Min)
	}
}

func TestLossShrinks(t *testing.T) {
	var sent, lost uint64
	c := New(func() (uint64, uint64) { return sent, lost })
	for i := 0; i < 10; i++ {
		sent += 1000
		lost += 100 // 10% loss
		c.Observe(c.Size(), 10*time.Millisecond)
	}
	if c.Size() != Min {
		t.Fatalf("lossy path: size = %d, want %d", c.Size(), Min)
	}
	for i := 0; i < 20; i++ {
		sent += 1000
		c.Observe(c.Size(), 10*time.Millisecond)
	}
	if c.Size() != Max {
		t.Fatalf("recovered path: size = %d, want %d", c.Size(), Max)
	}
}
