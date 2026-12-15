package tunnel

import (
	"crypto/rand"
	"errors"
	"io"
	"time"

	"github.com/quic-go/quic-go"

	"desktopconnector/internal/pb"
	"desktopconnector/internal/wire"
)

// speedPayload is sent repeatedly in download tests. Random, so that nothing
// along the path can compress it.
var speedPayload = func() []byte {
	b := make([]byte, wire.MaxDataPerFrame)
	rand.Read(b)
	return b
}()

const minSpeedTest = 100 * time.Millisecond

func (ss *Session) rejectStream(st *quic.Stream, err error) {
	wire.Write(st, wire.ErrorEnvelope(err))
	st.CancelRead(wire.StreamRejected)
	st.Close()
}

// serveSpeedTest handles one agent-opened speed-test stream.
func (ss *Session) serveSpeedTest(st *quic.Stream) {
	log := ss.srv.log.With("client", ss.ClientID, "session", ss.ID)
	st.SetReadDeadline(time.Now().Add(10 * time.Second))
	env, err := wire.Read(st)
	req := env.GetSpeedTest()
	if err != nil || req == nil {
		st.CancelRead(wire.StreamRejected)
		st.CancelWrite(wire.StreamRejected)
		return
	}
	maxDur := ss.srv.cfg.SpeedTestMaxDuration
	if maxDur <= 0 {
		ss.rejectStream(st, wire.Errorf(pb.ErrorCode_ERROR_CODE_PERMISSION_DENIED, "speed test is disabled on this server"))
		return
	}
	select {
	case ss.speedSem <- struct{}{}:
		defer func() { <-ss.speedSem }()
	default:
		ss.rejectStream(st, wire.Errorf(pb.ErrorCode_ERROR_CODE_RESOURCE_EXHAUSTED, "at most %d concurrent speed-test streams", cap(ss.speedSem)))
		return
	}
	select {
	case ss.srv.speedSem <- struct{}{}:
		defer func() { <-ss.srv.speedSem }()
	default:
		ss.rejectStream(st, wire.Errorf(pb.ErrorCode_ERROR_CODE_RESOURCE_EXHAUSTED, "server busy with other speed tests"))
		return
	}
	dur := time.Duration(req.GetDurationMs()) * time.Millisecond
	dur = min(max(dur, minSpeedTest), maxDur)
	start := time.Now()
	var n uint64
	switch req.GetDirection() {
	case pb.SpeedTestDirection_SPEED_TEST_DIRECTION_DOWNLOAD:
		st.CancelRead(wire.StreamCancelled) // nothing more to read
		st.SetWriteDeadline(start.Add(dur + 10*time.Second))
		for time.Since(start) < dur {
			if err = wire.Write(st, &pb.Envelope{Msg: &pb.Envelope_Data{Data: &pb.DataChunk{Offset: n, Data: speedPayload}}}); err != nil {
				break
			}
			n += uint64(len(speedPayload))
		}
	case pb.SpeedTestDirection_SPEED_TEST_DIRECTION_UPLOAD:
		// The agent sends for the requested duration; allow some slack, then cut off.
		st.SetReadDeadline(start.Add(dur + 5*time.Second))
		for {
			var e *pb.Envelope
			if e, err = wire.Read(st); err != nil {
				if errors.Is(err, io.EOF) {
					err = nil
				}
				break
			}
			d := e.GetData()
			if d == nil {
				err = errors.New("unexpected frame in upload test")
				break
			}
			n += uint64(len(d.GetData()))
		}
	default:
		ss.rejectStream(st, wire.Errorf(pb.ErrorCode_ERROR_CODE_INVALID_ARGUMENT, "unknown speed-test direction"))
		return
	}
	elapsed := time.Since(start)
	if err != nil {
		log.Info("speed test stream ended early", "direction", req.GetDirection().String(), "bytes", n, "err", err)
		st.CancelRead(wire.StreamCancelled)
		st.CancelWrite(wire.StreamCancelled)
		return
	}
	wire.Write(st, &pb.Envelope{Msg: &pb.Envelope_SpeedTestResult{SpeedTestResult: &pb.SpeedTestResult{Bytes: n, ElapsedNs: elapsed.Nanoseconds()}}})
	st.Close()
	log.Debug("speed test stream", "direction", req.GetDirection().String(), "bytes", n,
		"mbit_s", float64(n)*8/1e6/elapsed.Seconds())
}
