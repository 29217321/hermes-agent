// Package chunk implements the adaptive chunk-size controller.
//
// A chunk is the unit of one PullFile/PushChunk RPC on its own QUIC stream.
// The controller starts at 256 KiB and moves between 64 KiB and 1 MiB:
//
//   - The signal is the chunk "ACK latency": for a push, the time from sending
//     the chunk until the agent's ChunkAck arrives; for a pull, the time from
//     sending the request until the last byte arrives. It is smoothed with an
//     EWMA (weight 0.3 for the newest sample).
//   - Loss feedback comes from the QUIC connection statistics of the sending
//     side (packets sent / packets declared lost since the last decision).
//     The server only sees loss for data it sends, so pushes use both
//     signals and pulls use latency only (retransmissions show up as
//     latency).
//   - Decision, at most once every 2 samples:
//     loss > 2% or latency > High  -> halve (not below Min)
//     loss < 0.5% and latency < Low -> double (not above Max)
//     otherwise keep.
//
// Doubling on a fast path amortizes the per-request round trip; halving on a
// slow or lossy path keeps each chunk's completion time (and the cost of a
// retransmitted chunk) bounded, so parallel streams stay responsive.
package chunk

import (
	"sync"
	"time"
)

const (
	Min       = 64 << 10
	Initial   = 256 << 10
	Max       = 1 << 20
	SmallFile = 1 << 20 // files/ranges below this go in one request
)

// Defaults for the latency thresholds.
const (
	DefaultLow  = 250 * time.Millisecond
	DefaultHigh = 1000 * time.Millisecond
)

// LossStats returns cumulative packets sent and lost on the sending side.
type LossStats func() (sent, lost uint64)

// Controller is safe for concurrent use.
type Controller struct {
	mu        sync.Mutex
	size      int
	ewma      time.Duration
	samples   int
	lossFn    LossStats
	lastSent  uint64
	lastLost  uint64
	lastLoss  float64
	Low, High time.Duration
}

// New returns a controller at the initial size. lossFn may be nil.
func New(lossFn LossStats) *Controller {
	c := &Controller{size: Initial, lossFn: lossFn, Low: DefaultLow, High: DefaultHigh}
	if lossFn != nil {
		c.lastSent, c.lastLost = lossFn()
	}
	return c
}

// Size returns the chunk size to use for the next chunk.
func (c *Controller) Size() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.size
}

// Snapshot returns the current size, smoothed latency and last loss rate.
func (c *Controller) Snapshot() (int, time.Duration, float64) {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.size, c.ewma, c.lastLoss
}

// Observe records one completed chunk of n bytes that took latency.
func (c *Controller) Observe(n int, latency time.Duration) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.ewma == 0 {
		c.ewma = latency
	} else {
		c.ewma = (c.ewma*7 + latency*3) / 10
	}
	c.samples++
	if c.samples < 2 {
		return
	}
	loss := 0.0
	if c.lossFn != nil {
		sent, lost := c.lossFn()
		if ds := sent - c.lastSent; ds >= 32 {
			dl := lost - c.lastLost
			loss = float64(dl) / float64(ds)
			c.lastSent, c.lastLost = sent, lost
		}
	}
	c.lastLoss = loss
	switch {
	case loss > 0.02 || c.ewma > c.High:
		if c.size > Min {
			c.size = max(c.size/2, Min)
			c.samples = 0
		}
	case loss < 0.005 && c.ewma < c.Low:
		if c.size < Max {
			c.size = min(c.size*2, Max)
			c.samples = 0
		}
	}
}
