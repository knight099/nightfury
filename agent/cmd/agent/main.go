package main

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"fmt"
	"log"
	"log/slog"
	"net"
	"os"
	"os/signal"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"

	"github.com/google/uuid"

	"github.com/nightwatch/agent/internal/config"
	"github.com/nightwatch/agent/internal/control"
	"github.com/nightwatch/agent/internal/devicepair"
	"github.com/nightwatch/agent/internal/discovery"
	"github.com/nightwatch/agent/internal/localui"
	"github.com/nightwatch/agent/internal/pairing"
	"github.com/nightwatch/agent/internal/pipeline"
	"github.com/nightwatch/agent/internal/power"
	"github.com/nightwatch/agent/internal/republish"
	"github.com/nightwatch/agent/internal/store"
	"github.com/nightwatch/agent/internal/supervisor"
	"github.com/nightwatch/agent/webrtcsignal"
)

// discoveryInterval is how often the agent rescans the LAN for ONVIF
// cameras and reports results to the backend (override via env).
const defaultDiscoveryInterval = time.Minute

const agentVersion = "0.1.0"

type pairAdapter struct {
	backend   string
	store     *store.Store
	machineID string
	pubkey    string
	version   string
}

func (p *pairAdapter) IsPaired() bool { return p.store.Exists() }

func (p *pairAdapter) Pair(ctx context.Context, code string) error {
	c := pairing.NewClient(p.backend)
	resp, err := c.Pair(ctx, pairing.Request{
		Code: code, MachineID: p.machineID, Pubkey: p.pubkey, Version: p.version,
	})
	if err != nil {
		return err
	}
	return p.store.Save(store.Token{
		DeviceToken: resp.DeviceToken, RelayURL: resp.RelayURL,
		OrgID: resp.OrgID, AgentID: resp.AgentID,
	})
}

func main() {
	// config.Load() auto-loads .env from cwd before reading env vars.
	cfg := config.Load()
	slog.Info("agent starting")

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	// BACKEND_URL is now set by config.Load()'s dotenv loader if it wasn't
	// already in the environment.
	backend := os.Getenv("BACKEND_URL")
	if backend == "" {
		backend = "https://nightfury-backend.vercel.app"
	}

	if err := os.MkdirAll(cfg.StateDir, 0700); err != nil {
		slog.Warn("could not create state dir", "dir", cfg.StateDir, "err", err)
	}
	tokenPath := filepath.Join(cfg.StateDir, "token.json")
	s := store.New(tokenPath)

	if !s.Exists() {
		if cfg.DeviceToken != "" {
			if err := s.Save(store.Token{
				DeviceToken: cfg.DeviceToken,
				OrgID:       cfg.OrgID,
				AgentID:     cfg.AgentID,
			}); err != nil {
				slog.Error("failed to save preconfigured device token", "err", err)
				return
			}
			slog.Info("using preconfigured agent token; skipping pairing")
		} else if cfg.PairCode != "" {
			// The account-bound installer supplies a short-lived, one-time pair
			// code. The agent still creates its own keypair and receives a device
			// token only after redeeming the code, so no long-lived credential is
			// embedded in a downloaded file.
			mid := machineID()
			pub := ensurePubkey(cfg.StateDir)
			adapter := &pairAdapter{
				backend: backend, store: s, machineID: mid, pubkey: pub, version: agentVersion,
			}
			if err := adapter.Pair(ctx, cfg.PairCode); err != nil {
				slog.Error("automatic installer pairing failed", "err", err)
				return
			}
			slog.Info("installer pairing complete; starting tunnel")
		} else {
			pairMode := os.Getenv("AGENT_PAIR_MODE")
			mid := machineID()
			pub := ensurePubkey(cfg.StateDir)

			if pairMode == "localui" {
				// Legacy: user opens a local web page and enters a code from the dashboard.
				slog.Info("pairing via local UI", "ui_addr", cfg.LocalUIAddr)
				adapter := &pairAdapter{
					backend:   backend,
					store:     s,
					machineID: mid,
					pubkey:    pub,
					version:   agentVersion,
				}
				go func() {
					if err := localui.Serve(cfg.LocalUIAddr, adapter); err != nil {
						log.Printf("local UI server exited: %v", err)
					}
				}()
				ticker := time.NewTicker(2 * time.Second)
				defer ticker.Stop()
				for !s.Exists() {
					select {
					case <-ctx.Done():
						slog.Info("agent shutting down before pairing completed")
						return
					case <-ticker.C:
					}
				}
			} else {
				// Default: device-initiated provisioning.
				// Device generates NW-XXXX, registers with cloud, waits for customer to claim it.
				deviceID := loadOrCreateDeviceID(cfg.StateDir)
				code, err := devicepair.GenerateCode()
				if err != nil {
					// A box that cannot generate a secure code must fail
					// loudly, not fall back to a weaker generator.
					slog.Error("failed to generate pairing code", "err", err)
					return
				}
				dc := devicepair.NewClient(backend)

				displayCode, claimURL, err := dc.Provision(ctx, deviceID, code, pub, mid, agentVersion)
				if err != nil {
					slog.Error("device provision failed", "err", err)
					return
				}
				fmt.Print(devicepair.Banner(displayCode, claimURL))
				slog.Info("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
				slog.Info("DEVICE PAIRING CODE: "+displayCode, "action", "enter at nightwatch.ai → Cameras → Connect Device")
				slog.Info("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")

				// Keep the banner visible on an HDMI console (which has no
				// scrollback to refer back to) until the box is claimed, and
				// serve the same banner on the LAN for a customer with no
				// display attached. Both are cancelled together once
				// PollUntilClaimed returns — the LAN listener in particular
				// must not outlive the pairing window: unlike Serve (legacy
				// AGENT_PAIR_MODE=localui), ServeBanner has no auth check on
				// anything (it serves only a read-only page), so leaving it
				// up indefinitely would just be needless attack surface,
				// not a takeover path — but there is no reason to keep it
				// running after the box is claimed either.
				bannerCtx, stopBanner := context.WithCancel(ctx)
				go func() {
					ticker := time.NewTicker(30 * time.Second)
					defer ticker.Stop()
					for {
						select {
						case <-bannerCtx.Done():
							return
						case <-ticker.C:
							fmt.Print(devicepair.Banner(displayCode, claimURL))
						}
					}
				}()
				go func() {
					if err := localui.ServeBanner(bannerCtx, cfg.LocalUIAddr, displayCode, claimURL); err != nil {
						log.Printf("local UI banner server exited: %v", err)
					}
				}()

				tok, err := dc.PollUntilClaimed(ctx, deviceID)
				stopBanner()
				if err != nil {
					slog.Error("provisioning failed", "err", err)
					return
				}
				if err := s.Save(store.Token{
					DeviceToken: tok.DeviceToken,
					RelayURL:    tok.RelayURL,
					OrgID:       tok.OrgID,
					AgentID:     tok.AgentID,
				}); err != nil {
					slog.Error("failed to save device token", "err", err)
					return
				}
				slog.Info("device claimed — starting tunnel", "agent_id", tok.AgentID)
			}
		}
	}

	tok, err := s.Load()
	if err != nil {
		slog.Error("failed to load token after pairing", "err", err)
		return
	}

	if err := validateConfiguredIdentity(tok, cfg); err != nil {
		slog.Error("agent identity mismatch", "err", err)
		return
	}

	interval := defaultDiscoveryInterval
	if raw := os.Getenv("AGENT_DISCOVERY_INTERVAL"); raw != "" {
		if d, derr := time.ParseDuration(raw); derr == nil && d > 0 {
			interval = d
		}
	}
	go discovery.RunReporter(ctx, backend, tok.DeviceToken, interval)
	go discovery.RunResolver(ctx, backend, tok.DeviceToken, 10*time.Second)

	// Live view serves every camera the backend placed on this box (which is
	// how wizard-added cameras arrive), plus optional AGENT_CAMERAS for local
	// testing. Each camera's RTSP pull opens only while someone is watching.
	registry := republish.NewRegistry()
	sup := supervisor.New(loadCamerasFromEnv(), registry)
	go sup.PollAssignments(ctx, backend, tok.DeviceToken, assignmentsInterval())

	// Absolute: the pipeline runs with its own working directory.
	stateDir, err := filepath.Abs(cfg.StateDir)
	if err != nil {
		stateDir = cfg.StateDir
	}
	pipelineEnv := append(os.Environ(),
		"NIGHTWATCH_DEVICE_TOKEN="+tok.DeviceToken,
		"NIGHTWATCH_BACKEND_URL="+backend,
		// The pipeline's persist-first event outbox lives here, beside the
		// device token, so queued events survive a reboot.
		"NIGHTWATCH_STATE_DIR="+stateDir,
	)
	// Only supervise the Python pipeline sidecar when it is actually
	// installed. An agent without the pipeline directory still serves live
	// view; spawning a nonexistent interpreter would crash-loop forever.
	pipelinePython := venvPython(cfg.PipelineDir)
	if pipelineInstalled(cfg.PipelineDir, pipelinePython) {
		pipelineSup := pipeline.NewSupervisor(pipelinePython, cfg.PipelineDir, pipelineEnv)
		go func() {
			if err := pipelineSup.Run(ctx); err != nil && ctx.Err() == nil {
				log.Printf("pipeline supervisor stopped: %v", err)
			}
		}()
	} else {
		slog.Info("pipeline sidecar not installed, skipping supervision",
			"pipeline_dir", cfg.PipelineDir, "python", pipelinePython)
	}

	// An unknown camera fails fast: control.Client.handleOffer replies with
	// an explicit {"error": ...} signal_answer, so the browser falls back to
	// snapshot polling straight away.
	viewer := webrtcsignal.NewViewerServerWithSource(cfg.StreamTokenSecret, sup)
	controlClient := control.NewClient(backend, tok.DeviceToken, viewer)
	// The control context outlives ctx by a moment so the "off" notice the
	// power monitor sends on shutdown still reaches the backend.
	controlCtx, stopControl := context.WithCancel(context.Background())
	defer stopControl()
	go func() {
		if err := controlClient.Run(controlCtx); err != nil && controlCtx.Err() == nil {
			log.Printf("control client stopped: %v", err)
		}
	}()
	// Keeps a customer's own PC awake and tells the dashboard when it
	// sleeps anyway (internal/power).
	powerDone := make(chan struct{})
	go func() {
		defer close(powerDone)
		power.New(controlClient).Run(ctx)
	}()
	defer func() {
		<-powerDone
		controlClient.FlushNotices(2 * time.Second)
	}()

	if err := sup.Run(ctx); err != nil && err != context.Canceled {
		slog.Error("supervisor exited", "err", err)
	}
	slog.Info("agent shutting down")
}

// venvPython is the pipeline venv's interpreter (Scripts\python.exe on
// Windows, bin/python3 elsewhere).
func venvPython(pipelineDir string) string {
	if runtime.GOOS == "windows" {
		return filepath.Join(pipelineDir, ".venv", "Scripts", "python.exe")
	}
	return filepath.Join(pipelineDir, ".venv", "bin", "python3")
}

// pipelineInstalled reports whether the Python detection pipeline sidecar is
// actually present and runnable at the configured location: the pipeline
// directory must exist, contain main.py, and have an executable interpreter
// at the venv path the supervisor would spawn.
func pipelineInstalled(pipelineDir, pythonPath string) bool {
	if fi, err := os.Stat(pipelineDir); err != nil || !fi.IsDir() {
		return false
	}
	if _, err := os.Stat(filepath.Join(pipelineDir, "main.py")); err != nil {
		return false
	}
	fi, err := os.Stat(pythonPath)
	// Windows has no execute bit; existing is enough there.
	if err != nil || fi.IsDir() || (runtime.GOOS != "windows" && fi.Mode()&0111 == 0) {
		return false
	}
	return true
}

func validateConfiguredIdentity(tok store.Token, cfg config.Config) error {
	if cfg.OrgID != "" && tok.OrgID != "" && cfg.OrgID != tok.OrgID {
		return fmt.Errorf("token org_id %s does not match configured AGENT_ORG_ID %s", tok.OrgID, cfg.OrgID)
	}
	if cfg.AgentID != "" && tok.AgentID != "" && cfg.AgentID != tok.AgentID {
		return fmt.Errorf("token agent_id %s does not match configured AGENT_ID %s", tok.AgentID, cfg.AgentID)
	}
	return nil
}

// machineID returns /etc/machine-id if readable, otherwise a hex digest of
// hostname plus the first non-loopback MAC address.
func machineID() string {
	if b, err := os.ReadFile("/etc/machine-id"); err == nil {
		id := strings.TrimSpace(string(b))
		if id != "" {
			return id
		}
	}
	host, _ := os.Hostname()
	mac := ""
	if ifaces, err := net.Interfaces(); err == nil {
		for _, ifa := range ifaces {
			if ifa.Flags&net.FlagLoopback != 0 {
				continue
			}
			if len(ifa.HardwareAddr) > 0 {
				mac = ifa.HardwareAddr.String()
				break
			}
		}
	}
	sum := sha256.Sum256([]byte(host + "|" + mac))
	return hex.EncodeToString(sum[:])[:32]
}

// ensurePubkey returns the agent's base64-encoded ed25519 public key,
// generating a fresh keypair on first run and persisting it under dataDir.
func ensurePubkey(dataDir string) string {
	pubPath := filepath.Join(dataDir, "agent.key.pub")
	if b, err := os.ReadFile(pubPath); err == nil {
		return strings.TrimSpace(string(b))
	}
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		slog.Error("ed25519 keygen failed", "err", err)
		return ""
	}
	pubB64 := base64.StdEncoding.EncodeToString(pub)
	_ = os.WriteFile(filepath.Join(dataDir, "agent.key"), priv, 0600)
	_ = os.WriteFile(pubPath, []byte(pubB64), 0644)
	return pubB64
}

// loadOrCreateDeviceID reads a persistent device UUID from dataDir/device_id,
// generating and saving a new one on first run.
func loadOrCreateDeviceID(dataDir string) string {
	path := filepath.Join(dataDir, "device_id")
	if b, err := os.ReadFile(path); err == nil {
		id := strings.TrimSpace(string(b))
		if id != "" {
			return id
		}
	}
	id := uuid.New().String()
	_ = os.WriteFile(path, []byte(id), 0600)
	return id
}

// assignmentsInterval is how often the agent re-reads its camera placement.
// The request is a cheap 304 when nothing changed.
func assignmentsInterval() time.Duration {
	if raw := os.Getenv("AGENT_ASSIGNMENTS_INTERVAL"); raw != "" {
		if d, err := time.ParseDuration(raw); err == nil && d > 0 {
			return d
		}
	}
	return 30 * time.Second
}

// loadCamerasFromEnv parses AGENT_CAMERAS of the form
// "id1=url1,id2=url2,..." into supervisor.CameraSpec entries. Empty
// or unset env returns nil. Malformed entries (missing '=' or empty
// id/url) are skipped.
func loadCamerasFromEnv() []supervisor.CameraSpec {
	raw := os.Getenv("AGENT_CAMERAS")
	if raw == "" {
		return nil
	}
	var out []supervisor.CameraSpec
	for _, entry := range strings.Split(raw, ",") {
		entry = strings.TrimSpace(entry)
		if entry == "" {
			continue
		}
		eq := strings.Index(entry, "=")
		if eq <= 0 || eq == len(entry)-1 {
			continue
		}
		id := strings.TrimSpace(entry[:eq])
		url := strings.TrimSpace(entry[eq+1:])
		if id == "" || url == "" {
			continue
		}
		out = append(out, supervisor.CameraSpec{ID: id, URL: url})
	}
	return out
}
