package control

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"
	"sync"
	"time"
)

// Output is one local actuator (siren, strobe, relay) the backend may switch
// via an edge_output command. Most LAN relays and IP sirens (Shelly, Sonoff
// DIY, many PoE sirens) take a plain HTTP request to turn on and off, so an
// output is just two URLs. The URLs live only on this box: the cloud sends a
// name, never an address or credential.
type Output struct {
	On     string `json:"on"`
	Off    string `json:"off,omitempty"`
	Method string `json:"method,omitempty"` // default GET
}

const (
	minOutputDuration = 1 * time.Second
	maxOutputDuration = 2 * time.Minute
)

// outputs switches named Outputs on for a bounded time. A repeat command for
// an output that is already on extends its timer instead of re-triggering.
type outputs struct {
	defs   map[string]Output
	client *http.Client

	mu     sync.Mutex
	timers map[string]*time.Timer
}

// loadOutputs reads NW_OUTPUTS, a JSON object of name -> Output, e.g.
//
//	{"dock-1": {"on": "http://192.168.1.50/relay/0?turn=on",
//	            "off": "http://192.168.1.50/relay/0?turn=off"}}
//
// Unset or invalid config yields an empty set: edge_output commands are then
// logged and ignored.
func loadOutputs() *outputs {
	o := newOutputs(nil)
	raw := os.Getenv("NW_OUTPUTS")
	if raw == "" {
		return o
	}
	defs := map[string]Output{}
	if err := json.Unmarshal([]byte(raw), &defs); err != nil {
		log.Printf("NW_OUTPUTS ignored: invalid JSON: %v", err)
		return o
	}
	o.defs = defs
	log.Printf("edge outputs configured: %d", len(defs))
	return o
}

func newOutputs(defs map[string]Output) *outputs {
	if defs == nil {
		defs = map[string]Output{}
	}
	return &outputs{
		defs:   defs,
		client: &http.Client{Timeout: 5 * time.Second},
		timers: map[string]*time.Timer{},
	}
}

// handle switches the named output on, then off after duration.
func (o *outputs) handle(ctx context.Context, msg map[string]any) {
	if o == nil {
		return
	}
	name, _ := msg["output"].(string)
	def, ok := o.defs[name]
	if !ok || def.On == "" {
		log.Printf("edge_output %q ignored: not configured on this box", name)
		return
	}
	secs, _ := msg["duration_s"].(float64)
	d := time.Duration(secs * float64(time.Second))
	if d < minOutputDuration {
		d = minOutputDuration
	}
	if d > maxOutputDuration {
		d = maxOutputDuration
	}

	o.mu.Lock()
	if t, running := o.timers[name]; running {
		// Already on: keep it on for another full duration.
		t.Reset(d)
		o.mu.Unlock()
		log.Printf("edge_output %q extended by %s", name, d)
		return
	}
	o.timers[name] = time.AfterFunc(d, func() { o.switchOff(name, def) })
	o.mu.Unlock()

	if err := o.call(ctx, def, def.On); err != nil {
		log.Printf("edge_output %q on failed: %v", name, err)
		return
	}
	log.Printf("edge_output %q on for %s", name, d)
}

func (o *outputs) switchOff(name string, def Output) {
	o.mu.Lock()
	delete(o.timers, name)
	o.mu.Unlock()
	if def.Off == "" {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := o.call(ctx, def, def.Off); err != nil {
		log.Printf("edge_output %q off failed: %v", name, err)
	}
}

func (o *outputs) call(ctx context.Context, def Output, target string) error {
	method := def.Method
	if method == "" {
		method = http.MethodGet
	}
	req, err := http.NewRequestWithContext(ctx, method, target, nil)
	if err != nil {
		return err
	}
	resp, err := o.client.Do(req)
	if err != nil {
		return err
	}
	resp.Body.Close()
	if resp.StatusCode >= 300 {
		return fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	return nil
}
