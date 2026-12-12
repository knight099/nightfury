package supervisor

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"time"

	"github.com/nightwatch/agent/internal/protocol"
)

// assignmentsResponse is the subset of GET /internal/assignments the live
// view needs. The pipeline reads the same endpoint for detection config.
type assignmentsResponse struct {
	Assignments []struct {
		CameraID   string `json:"camera_id"`
		IngestMode string `json:"ingest_mode"`
		RTSPURL    string `json:"rtsp_url"`
	} `json:"assignments"`
}

// FetchAssignments returns the RTSP cameras the backend placed on this box.
// etag is the previous ETag; a 304 returns changed=false.
func FetchAssignments(ctx context.Context, client *http.Client, backendURL, deviceToken, etag string) (specs []CameraSpec, newETag string, changed bool, err error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, backendURL+"/internal/assignments", nil)
	if err != nil {
		return nil, etag, false, err
	}
	req.Header.Set("Authorization", "Bearer "+deviceToken)
	req.Header.Set(protocol.Header, protocol.Version)
	if etag != "" {
		req.Header.Set("If-None-Match", etag)
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, etag, false, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotModified {
		return nil, etag, false, nil
	}
	if resp.StatusCode != http.StatusOK {
		return nil, etag, false, fmt.Errorf("GET /internal/assignments: %s", resp.Status)
	}
	var body assignmentsResponse
	if err := json.NewDecoder(resp.Body).Decode(&body); err != nil {
		return nil, etag, false, err
	}
	for _, a := range body.Assignments {
		if a.IngestMode == "rtsp_pull" && a.RTSPURL != "" {
			specs = append(specs, CameraSpec{ID: a.CameraID, URL: a.RTSPURL})
		}
	}
	return specs, resp.Header.Get("ETag"), true, nil
}

// PollAssignments keeps the supervisor's camera set in step with the
// backend until ctx is cancelled. Errors are logged and retried; the last
// good set stays in place meanwhile, so a backend blip never cuts live view.
func (s *Supervisor) PollAssignments(ctx context.Context, backendURL, deviceToken string, interval time.Duration) {
	client := &http.Client{Timeout: 15 * time.Second}
	etag := ""
	for {
		specs, next, changed, err := FetchAssignments(ctx, client, backendURL, deviceToken, etag)
		switch {
		case err != nil:
			if ctx.Err() == nil {
				log.Printf("supervisor: assignments fetch failed: %v", err)
			}
		case changed:
			etag = next
			s.SetAssigned(specs)
			log.Printf("supervisor: %d camera(s) available for live view", len(specs))
		}
		if !sleepCtx(ctx, interval) {
			return
		}
	}
}
