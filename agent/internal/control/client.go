// Package control implements the agent's outbound control WebSocket client.
//
// The agent dials the backend's POST /api/agents/me/control WebSocket
// endpoint (authenticated via the agent's device token), and answers
// signal_offer messages pushed by the backend on behalf of dashboard
// viewers requesting a WebRTC feed. Each offer is handled by calling
// webrtcsignal.ViewerServer.HandleOffer directly (no HTTP round trip),
// and the resulting SDP answer is written back as a signal_answer message.
package control

import (
	"context"
	"log"
	"net/http"
	"net/url"
	"sync"
	"time"

	"github.com/gorilla/websocket"
	"github.com/pion/webrtc/v4"

	"github.com/nightwatch/agent/internal/discovery"
	"github.com/nightwatch/agent/internal/power"
	"github.com/nightwatch/agent/internal/protocol"
	"github.com/nightwatch/agent/webrtcsignal"
)

// Client maintains a reconnecting WebSocket connection to the backend's
// agent control channel and dispatches incoming WebRTC signaling offers to
// a local ViewerServer.
type Client struct {
	backendURL  string
	deviceToken string
	viewer      *webrtcsignal.ViewerServer
	scan        scanState
	outputs     *outputs

	// Notices for the backend (power state), queued while disconnected and
	// written in order once connected.
	noticeMu sync.Mutex
	notices  []power.Notice
	wake     chan struct{}
}

// maxNotices bounds the queue while the backend is unreachable.
const maxNotices = 32

// SendNotice queues n for the backend; never blocks.
func (c *Client) SendNotice(n power.Notice) {
	c.noticeMu.Lock()
	if len(c.notices) >= maxNotices {
		c.notices = c.notices[1:]
	}
	c.notices = append(c.notices, n)
	c.noticeMu.Unlock()
	select {
	case c.wake <- struct{}{}:
	default:
	}
}

// FlushNotices waits up to d for the queue to empty.
func (c *Client) FlushNotices(d time.Duration) {
	deadline := time.Now().Add(d)
	for time.Now().Before(deadline) {
		c.noticeMu.Lock()
		n := len(c.notices)
		c.noticeMu.Unlock()
		if n == 0 {
			return
		}
		time.Sleep(50 * time.Millisecond)
	}
}

// writeNotices sends queued notices on conn until it fails or done closes.
func (c *Client) writeNotices(conn *websocket.Conn, writeMu *sync.Mutex, done <-chan struct{}) {
	for {
		for {
			c.noticeMu.Lock()
			if len(c.notices) == 0 {
				c.noticeMu.Unlock()
				break
			}
			n := c.notices[0]
			c.noticeMu.Unlock()
			writeMu.Lock()
			err := conn.WriteJSON(n)
			writeMu.Unlock()
			if err != nil {
				return // kept in the queue for the next connection
			}
			c.noticeMu.Lock()
			if len(c.notices) > 0 {
				c.notices = c.notices[1:]
			}
			c.noticeMu.Unlock()
		}
		select {
		case <-c.wake:
		case <-done:
			return
		}
	}
}

// NewClient builds a control Client. backendURL is the plain http(s)
// backend base URL (e.g. "https://api.example.com"); it is translated to
// ws(s):// internally. deviceToken authenticates the agent to the backend.
// viewer answers WebRTC offers for cameras published on this agent.
func NewClient(backendURL, deviceToken string, viewer *webrtcsignal.ViewerServer) *Client {
	return &Client{backendURL: backendURL, deviceToken: deviceToken, viewer: viewer, outputs: loadOutputs(),
		wake: make(chan struct{}, 1)}
}

// Run connects to the control channel and processes messages until ctx is
// canceled, reconnecting with exponential backoff (capped at 30s) on any
// disconnect or dial error. It returns ctx.Err() when ctx is canceled.
func (c *Client) Run(ctx context.Context) error {
	backoff := time.Second
	for {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if err := c.runOnce(ctx); err != nil {
			log.Printf("control channel disconnected: %v, retrying in %s", err, backoff)
		}
		select {
		case <-time.After(backoff):
		case <-ctx.Done():
			return ctx.Err()
		}
		if backoff < 30*time.Second {
			backoff *= 2
		}
	}
}

// runOnce dials the control WebSocket once and reads messages until the
// connection errors or closes. Each signal_offer is dispatched to its own
// goroutine (handleOffer) so a slow ICE gathering step on one offer doesn't
// block other concurrently arriving offers (e.g. two dashboard tabs
// requesting a view at once).
func (c *Client) runOnce(ctx context.Context) error {
	u, err := url.Parse(c.backendURL)
	if err != nil {
		return err
	}
	switch u.Scheme {
	case "https":
		u.Scheme = "wss"
	case "http":
		u.Scheme = "ws"
	default:
		u.Scheme = "wss"
	}
	u.Path = "/api/agents/me/control"

	// The device token goes in an Authorization header, never a query
	// string: query-string secrets leak into access logs, proxy logs and
	// APM traces. The browser-WebSocket limitation that would force a query
	// param does not apply here — this endpoint's only client is this Go
	// agent, and gorilla/websocket lets us set arbitrary handshake headers.
	header := http.Header{}
	header.Set("Authorization", "Bearer "+c.deviceToken)
	header.Set(protocol.Header, protocol.Version)

	conn, _, err := websocket.DefaultDialer.DialContext(ctx, u.String(), header)
	if err != nil {
		return err
	}
	defer conn.Close()

	// gorilla/websocket connections are not safe for concurrent writes
	// (or concurrent reads) from multiple goroutines. handleOffer runs in
	// its own goroutine per offer and writes the signal_answer reply, so
	// all writes to conn — from any goroutine spawned for this connection
	// — must go through this single mutex, held for the duration of each
	// write. runOnce itself never writes to conn, only reads; queued
	// notices are written by writeNotices under the same mutex.
	var writeMu sync.Mutex
	done := make(chan struct{})
	defer close(done)
	go c.writeNotices(conn, &writeMu, done)

	for {
		var msg map[string]any
		if err := conn.ReadJSON(&msg); err != nil {
			return err
		}
		switch msg["type"] {
		case "signal_offer":
			go c.handleOffer(conn, &writeMu, msg)
		case "scan_now":
			// Fire-and-forget: no reply is expected or sent on this
			// socket. Runs in its own goroutine, guarded by c.scan's
			// mutex+cooldown, so it never blocks this read loop and a
			// burst of scan_now messages never overlaps into concurrent
			// ONVIF probes.
			go c.scan.handleScanNow(ctx, c.backendURL, c.deviceToken)
		case "edge_output":
			// Fire-and-forget: switch a configured local siren/relay on for
			// a bounded time. Unknown names are logged and ignored.
			go c.outputs.handle(ctx, msg)
		case "resolve_channels":
			// Fire-and-forget, same as scan_now: results land via
			// POST /api/agents/me/discovered, not a reply on this socket.
			go discovery.ResolveChannels(ctx, c.backendURL, c.deviceToken)
		default:
			continue
		}
	}
}

// handleOffer decodes a signal_offer message, resolves it via
// viewer.HandleOffer, and writes back a signal_answer reply. writeMu must
// be the same mutex shared by every goroutine writing to conn.
//
// Wire format: `offer` and `answer` are RAW SDP STRINGS, not marshalled
// webrtc.SessionDescription objects. This matches the existing relay
// contract (backend's WebRTCOfferRequest.offer / WebRTCAnswerResponse.answer
// are both typed `str`, and the browser sends/expects a bare SDP string),
// so the SessionDescription wrapper only exists locally inside this function.
//
// handleOffer ALWAYS replies with a signal_answer — including an explicit
// {"error": "..."} form on any failure path — so the backend's
// ControlRegistry.request_signal fails fast instead of waiting out its full
// ~10s timeout on a knowable failure (e.g. camera not published locally).
func (c *Client) handleOffer(conn *websocket.Conn, writeMu *sync.Mutex, msg map[string]any) {
	cameraID, _ := msg["camera_id"].(string)
	viewToken, _ := msg["view_token"].(string)
	// "sub" for grids and phones, "main" (or absent) for full screen.
	quality, _ := msg["quality"].(string)
	requestID, _ := msg["request_id"].(string)

	reply := func(payload map[string]any) {
		payload["type"] = "signal_answer"
		payload["request_id"] = requestID
		writeMu.Lock()
		defer writeMu.Unlock()
		if err := conn.WriteJSON(payload); err != nil {
			log.Printf("failed to send signal_answer for camera %s: %v", cameraID, err)
		}
	}

	offerSDP, ok := msg["offer"].(string)
	if !ok || offerSDP == "" {
		log.Printf("bad offer payload for camera %s: offer is not a non-empty SDP string", cameraID)
		reply(map[string]any{"error": "offer must be a non-empty SDP string"})
		return
	}
	offer := webrtc.SessionDescription{Type: webrtc.SDPTypeOffer, SDP: offerSDP}

	answer, err := c.viewer.HandleOffer(cameraID, viewToken, quality, offer)
	if err != nil {
		log.Printf("HandleOffer failed for camera %s: %v", cameraID, err)
		reply(map[string]any{"error": err.Error()})
		return
	}

	reply(map[string]any{"answer": answer.SDP})
}
