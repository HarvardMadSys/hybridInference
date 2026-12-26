// High-concurrency paced OpenAI-compatible mock upstream and frame-verifying
// SSE load generator for HybridInference Issue #2118 benchmarks.
//
// Subcommands:
//
//	mock  Paced SSE mock server with drift-free scheduling and incremental TTFT capture.
//	load  3-phase (Warm-up -> Steady Measurement -> Graceful Drain) multi-account loadgen
//	      with numbered-frame integrity, request-start-cohort paired TTFT, and disconnect check.
package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"net/http/httptrace"
	"os"
	"os/signal"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

const (
	maxTimingsStored = 2_000_000 // per-trial safety cap; reset between trials via /__mock__/reset or /__mock__/drain
	histB0End        = 1000      // [0, 100) ms @ 0.1 ms
	histB1End        = 1900      // [100, 1000) ms @ 1 ms
	histBuckets      = 13800     // [1000, 120000] ms @ 10 ms (~110 KiB fixed RAM)
)

var (
	engineBuildVersion = "dev"
	engineSourceSHA256 = ""
	engineGitCommit    = "unknown"
)

type latencyHistogram struct {
	buckets [histBuckets]atomic.Uint64
	count   atomic.Uint64
	maxBits atomic.Uint64
}

func (h *latencyHistogram) Record(ms float64) {
	if ms < 0 {
		ms = 0
	}
	h.count.Add(1)
	for {
		cur := h.maxBits.Load()
		if ms <= math.Float64frombits(cur) || h.maxBits.CompareAndSwap(cur, math.Float64bits(ms)) {
			break
		}
	}
	var idx int
	switch {
	case ms < 100.0:
		idx = int(ms * 10.0)
	case ms < 1000.0:
		idx = histB0End + int(ms-100.0)
	default:
		idx = min(histBuckets-1, histB1End+int((ms-1000.0)*0.1))
	}
	h.buckets[idx].Add(1)
}

type percentileSummary struct {
	Count int     `json:"count"`
	P50   float64 `json:"p50"`
	P95   float64 `json:"p95"`
	P99   float64 `json:"p99"`
	Max   float64 `json:"max"`
}

func (h *latencyHistogram) Summary() percentileSummary {
	total := h.count.Load()
	if total == 0 {
		return percentileSummary{}
	}
	maxVal := math.Float64frombits(h.maxBits.Load())
	targets := [3]uint64{
		max(1, uint64(math.Ceil(0.50*float64(total)))),
		max(1, uint64(math.Ceil(0.95*float64(total)))),
		max(1, uint64(math.Ceil(0.99*float64(total)))),
	}
	found := [3]float64{maxVal, maxVal, maxVal}
	var acc uint64
	for i, ti := 0, 0; i < histBuckets && ti < 3; i++ {
		if c := h.buckets[i].Load(); c > 0 {
			acc += c
			for ti < 3 && acc >= targets[ti] {
				mid := (float64(i) + 0.5) * 0.1
				if i >= histB1End {
					mid = 1000.0 + (float64(i-histB1End)+0.5)*10.0
				} else if i >= histB0End {
					mid = 100.5 + float64(i-histB0End)
				}
				found[ti] = math.Min(maxVal, mid)
				ti++
			}
		}
	}
	return percentileSummary{int(total), round3(found[0]), round3(found[1]), round3(found[2]), round3(maxVal)}
}

func round3(v float64) float64 { return math.Round(v*1000) / 1000 }
func round4(v float64) float64 { return math.Round(v*10000) / 10000 }

func compactString(s string, maxLen int) string {
	if out := strings.Join(strings.Fields(s), " "); len(out) > maxLen {
		return out[:maxLen]
	} else {
		return out
	}
}

func classifyHTTPError(code int, raw []byte) string {
	trimmed := bytes.TrimSpace(raw)
	reason := ""
	var m map[string]any
	if len(trimmed) > 0 && json.Unmarshal(trimmed, &m) == nil {
		switch v := m["detail"].(type) {
		case string:
			reason = v
		case map[string]any:
			reason, _ = v["message"].(string)
			if reason == "" {
				reason, _ = v["code"].(string)
			}
		}
		if reason == "" {
			if e, ok := m["error"].(string); ok {
				reason = e
			} else if em, ok := m["error"].(map[string]any); ok {
				c, _ := em["code"].(string)
				if c == "" {
					c, _ = em["type"].(string)
				}
				msg, _ := em["message"].(string)
				reason = strings.Trim(strings.Join([]string{c, msg}, ": "), ": ")
			}
		}
		if reason == "" {
			c, _ := m["error_code"].(string)
			msg, _ := m["message"].(string)
			reason = strings.Trim(strings.Join([]string{c, msg}, ": "), ": ")
		}
	}
	if reason == "" {
		reason = string(trimmed)
	}
	if reason = compactString(reason, 120); reason == "" {
		if reason = http.StatusText(code); reason == "" {
			reason = "unknown"
		}
	}
	return fmt.Sprintf("%d:%s", code, reason)
}

func extractBracketTag(raw, prefix []byte) string {
	if start := bytes.Index(raw, prefix); start >= 0 {
		rest := raw[start+len(prefix):]
		if end := bytes.IndexByte(rest, ']'); end > 0 && end <= 128 {
			return string(rest[:end])
		}
	}
	return ""
}

func doJSON(client *http.Client, method, url string, out any) error {
	req, err := http.NewRequest(method, url, nil)
	if err != nil {
		return err
	}
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		_, _ = io.Copy(io.Discard, resp.Body)
		return fmt.Errorf("%s %s status %d", method, url, resp.StatusCode)
	}
	if out == nil {
		_, _ = io.Copy(io.Discard, resp.Body)
		return nil
	}
	if rawDst, ok := out.(*json.RawMessage); ok {
		raw, err := io.ReadAll(resp.Body)
		if err != nil || !json.Valid(raw) {
			return fmt.Errorf("%s %s invalid json: %v", method, url, err)
		}
		*rawDst = json.RawMessage(raw)
		return nil
	}
	return json.NewDecoder(resp.Body).Decode(out)
}

func sleepCtx(ctx context.Context, d time.Duration) bool {
	if d <= 0 {
		return ctx.Err() == nil
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
		return true
	case <-ctx.Done():
		return false
	}
}

func isValidBenchID(s string) bool {
	if len(s) == 0 || len(s) > 128 {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < 0x21 || s[i] > 0x7e {
			return false
		}
	}
	return true
}

func newStreamRequest(
	ctx context.Context, endpoint, apiKey, model, benchID string, frames int, intervalMs float64, padding string,
) (*http.Request, error) {
	content := fmt.Sprintf("[bench_id:%s][frames:%d][interval_ms:%.3f] %s", benchID, frames, intervalMs, padding)
	body, _ := json.Marshal(map[string]any{
		"model": model, "stream": true,
		"stream_options": map[string]any{"include_usage": true},
		"messages":       []map[string]string{{"role": "user", "content": content}},
	})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	if benchID != "" {
		req.Header.Set("X-Request-ID", benchID)
		req.Header.Set("User-Agent", benchID)
	}
	if apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+apiKey)
	}
	return req, nil
}

type sseChunk struct {
	Choices []struct {
		Delta struct {
			Content string `json:"content"`
		} `json:"delta"`
	} `json:"choices"`
	Usage *struct {
		PromptTokens     int `json:"prompt_tokens"`
		CompletionTokens int `json:"completion_tokens"`
	} `json:"usage"`
}

// forEachSSEFrame parses SSE lines from body, calling onFrame for each numbered content
// frame. Returning false from onFrame stops reading early (used by disconnect checks).
func forEachSSEFrame(body io.Reader, onFrame func(idx int) bool) (sawDone bool, readErr error) {
	sawDone, _, _, _, _, readErr = forEachSSEFrameWithUsage(body, onFrame)
	return sawDone, readErr
}

func forEachSSEFrameWithUsage(
	body io.Reader, onFrame func(idx int) bool,
) (sawDone, sawUsage, trailingAfterDone bool, promptTokens, completionTokens int, readErr error) {
	reader := bufio.NewReaderSize(body, 8192)
	pending := ""
	consumePending := func() bool {
		for len(pending) > 0 {
			start := strings.IndexByte(pending, '[')
			if start < 0 {
				pending = ""
				return true
			}
			if start > 0 {
				pending = pending[start:]
			}
			if len(pending) < 8 {
				// Keep potential split marker prefix ("[", "[0", ..., "[000000") across SSE chunks.
				allDigits := true
				for i := 1; i < len(pending); i++ {
					if pending[i] < '0' || pending[i] > '9' {
						allDigits = false
						break
					}
				}
				if allDigits {
					return true
				}
				pending = pending[1:]
				continue
			}
			if pending[7] == ']' {
				n := 0
				valid := true
				for i := 1; i < 7; i++ {
					if pending[i] < '0' || pending[i] > '9' {
						valid = false
						break
					}
					n = n*10 + int(pending[i]-'0')
				}
				if valid {
					pending = pending[8:]
					if !onFrame(n) {
						return false
					}
					continue
				}
			}
			pending = pending[1:]
		}
		return true
	}

	for {
		line, err := reader.ReadBytes('\n')
		if len(line) > 0 && bytes.HasPrefix(line, []byte("data:")) {
			raw := bytes.TrimSpace(line[5:])
			if sawDone {
				if len(raw) > 0 {
					trailingAfterDone = true
				}
			} else if bytes.Equal(raw, []byte("[DONE]")) {
				sawDone = true
			} else if bytes.Contains(raw, []byte("delta")) || bytes.Contains(raw, []byte("usage")) {
				var ch sseChunk
				if json.Unmarshal(raw, &ch) == nil {
					if ch.Usage != nil {
						sawUsage = true
						promptTokens = ch.Usage.PromptTokens
						completionTokens = ch.Usage.CompletionTokens
					}
					if len(ch.Choices) > 0 && ch.Choices[0].Delta.Content != "" {
						pending += ch.Choices[0].Delta.Content
						if !consumePending() {
							return sawDone, sawUsage, trailingAfterDone, promptTokens, completionTokens, nil
						}
					}
				}
			}
		}
		if err != nil {
			if !errors.Is(err, io.EOF) {
				readErr = err
			}
			return sawDone, sawUsage, trailingAfterDone, promptTokens, completionTokens, readErr
		}
	}
}

// ---------------------------------------------------------------------------
// Subcommand: mock
// ---------------------------------------------------------------------------

type mockReqBody struct {
	Model         string `json:"model"`
	Stream        bool   `json:"stream"`
	StreamOptions *struct {
		IncludeUsage bool `json:"include_usage"`
	} `json:"stream_options"`
}

type mockStats struct {
	ActiveStreams     int64 `json:"active_streams"`
	TotalRequests     int64 `json:"total_requests"`
	CompletedStreams  int64 `json:"completed_streams"`
	ClientDisconnects int64 `json:"client_disconnects"`
	InFlight          int64 `json:"in_flight"`
	PeakInFlight      int64 `json:"peak_in_flight"`
}

type mockAttemptEvent struct {
	Seq              int64  `json:"seq"`
	BenchID          string `json:"bench_id"`
	EndpointAlias    string `json:"endpoint_alias"`
	AttemptSeq       int    `json:"attempt_seq"`
	Model            string `json:"model"`
	Stream           bool   `json:"stream"`
	ReceivedUnixUs   int64  `json:"received_unix_us"`
	FirstContentUs   int64  `json:"first_content_us"`
	EndUs            int64  `json:"end_us"`
	Status           int    `json:"status"`
	Outcome          string `json:"outcome"`
	FramesSent       int    `json:"frames_sent"`
	PromptTokens     int    `json:"prompt_tokens"`
	CompletionTokens int    `json:"completion_tokens"`
	UsageReported    bool   `json:"usage_reported"`
}

type mockEventsResponse struct {
	Events            []mockAttemptEvent `json:"events"`
	NextCursor        int64              `json:"next_cursor"`
	DroppedEvents     int64              `json:"dropped_events"`
	ActiveStreams     int64              `json:"active_streams"`
	TotalRequests     int64              `json:"total_requests"`
	CompletedStreams  int64              `json:"completed_streams"`
	ClientDisconnects int64              `json:"client_disconnects"`
}

type mockTimingsResponse struct {
	TimingsUs      map[string]int64   `json:"timings_us"`
	DroppedTimings int64              `json:"dropped_timings"`
	Events         []mockAttemptEvent `json:"events"`
	DroppedEvents  int64              `json:"dropped_events"`
}

type mockDrainResponse struct {
	TimingsUs         map[string]int64   `json:"timings_us"`
	DroppedTimings    int64              `json:"dropped_timings"`
	Events            []mockAttemptEvent `json:"events"`
	DroppedEvents     int64              `json:"dropped_events"`
	ActiveStreams     int64              `json:"active_streams"`
	TotalRequests     int64              `json:"total_requests"`
	CompletedStreams  int64              `json:"completed_streams"`
	ClientDisconnects int64              `json:"client_disconnects"`
	InFlight          int64              `json:"in_flight"`
	PeakInFlight      int64              `json:"peak_in_flight"`
}

type mockBarrier struct {
	mu      sync.Mutex
	target  int
	arrived int
	release chan struct{}
	closed  bool
}

func (b *mockBarrier) wait(ctx context.Context, timeout time.Duration) (reached bool, cancelled bool) {
	b.mu.Lock()
	b.arrived++
	if b.arrived >= b.target && !b.closed {
		b.closed = true
		close(b.release)
		b.mu.Unlock()
		return true, false
	}
	ch := b.release
	b.mu.Unlock()

	t := time.NewTimer(timeout)
	defer t.Stop()
	select {
	case <-ch:
		return true, false
	case <-t.C:
		return false, false
	case <-ctx.Done():
		return false, true
	}
}

type mockServer struct {
	defaultTTFT, defaultInterval                                        time.Duration
	defaultFrames                                                       int
	expectedModel                                                       string
	active, total, completed, disconnects, droppedTiming, droppedEvents atomic.Int64
	inFlight, peakInFlight                                              atomic.Int64
	timingsMu                                                           sync.Mutex
	timings                                                             map[string]int64
	eventsMu                                                            sync.Mutex
	attemptCounts                                                       map[string]int
	events                                                              []mockAttemptEvent
	nextEventSeq                                                        int64
	barriersMu                                                          sync.Mutex
	barriers                                                            map[string]*mockBarrier
}

func (m *mockServer) enterInFlight() {
	cur := m.inFlight.Add(1)
	for {
		prev := m.peakInFlight.Load()
		if cur <= prev || m.peakInFlight.CompareAndSwap(prev, cur) {
			return
		}
	}
}

func (m *mockServer) getBarrier(name string, target int) *mockBarrier {
	m.barriersMu.Lock()
	defer m.barriersMu.Unlock()
	if m.barriers == nil {
		m.barriers = make(map[string]*mockBarrier)
	}
	b, ok := m.barriers[name]
	if !ok {
		b = &mockBarrier{target: target, release: make(chan struct{})}
		m.barriers[name] = b
	}
	return b
}

func (m *mockServer) recordTiming(benchID string, us int64) {
	if benchID == "" {
		return
	}
	m.timingsMu.Lock()
	if len(m.timings) < maxTimingsStored {
		m.timings[benchID] = us
	} else {
		m.droppedTiming.Add(1)
	}
	m.timingsMu.Unlock()
}

func (m *mockServer) nextAttempt(benchID string) int {
	if benchID == "" {
		return 1
	}
	m.eventsMu.Lock()
	m.attemptCounts[benchID]++
	seq := m.attemptCounts[benchID]
	m.eventsMu.Unlock()
	return seq
}

func (m *mockServer) recordAttempt(ev mockAttemptEvent) {
	if ev.BenchID == "" {
		return
	}
	m.eventsMu.Lock()
	m.nextEventSeq++
	ev.Seq = m.nextEventSeq
	if len(m.events) < maxTimingsStored {
		m.events = append(m.events, ev)
	} else {
		m.droppedEvents.Add(1)
	}
	m.eventsMu.Unlock()
}

func (m *mockServer) eventsAfter(after int64) ([]mockAttemptEvent, int64, int64) {
	m.eventsMu.Lock()
	defer m.eventsMu.Unlock()
	nextCursor := m.nextEventSeq
	dropped := m.droppedEvents.Load()
	if len(m.events) == 0 || m.events[len(m.events)-1].Seq <= after {
		return []mockAttemptEvent{}, nextCursor, dropped
	}
	lo, hi := 0, len(m.events)
	for lo < hi {
		mid := (lo + hi) / 2
		if m.events[mid].Seq <= after {
			lo = mid + 1
		} else {
			hi = mid
		}
	}
	out := make([]mockAttemptEvent, len(m.events)-lo)
	copy(out, m.events[lo:])
	return out, nextCursor, dropped
}

func (m *mockServer) swapEvents() ([]mockAttemptEvent, int64) {
	m.eventsMu.Lock()
	drained := m.events
	m.events = make([]mockAttemptEvent, 0, 4096)
	m.attemptCounts = make(map[string]int, 4096)
	m.eventsMu.Unlock()
	if drained == nil {
		drained = []mockAttemptEvent{}
	}
	return drained, m.droppedEvents.Swap(0)
}

func (m *mockServer) resetAll() {
	m.timingsMu.Lock()
	m.timings = make(map[string]int64, 4096)
	m.timingsMu.Unlock()
	m.droppedTiming.Store(0)

	m.eventsMu.Lock()
	m.events = make([]mockAttemptEvent, 0, 4096)
	m.attemptCounts = make(map[string]int, 4096)
	m.nextEventSeq = 0
	m.eventsMu.Unlock()
	m.droppedEvents.Store(0)

	m.total.Store(0)
	m.completed.Store(0)
	m.disconnects.Store(0)
	m.peakInFlight.Store(m.inFlight.Load())
	m.barriersMu.Lock()
	m.barriers = make(map[string]*mockBarrier)
	m.barriersMu.Unlock()
}

func (m *mockServer) swapTimings() (map[string]int64, int64) {
	m.timingsMu.Lock()
	drained := m.timings
	m.timings = make(map[string]int64, 4096)
	m.timingsMu.Unlock()
	return drained, m.droppedTiming.Swap(0)
}

func (m *mockServer) handleCompletions(w http.ResponseWriter, r *http.Request) {
	m.handleCompletionsWithAlias(w, r, "")
}

func (m *mockServer) handleCompletionsWithAlias(w http.ResponseWriter, r *http.Request, defaultAlias string) {
	tRecv := time.Now()
	if r.Method != http.MethodPost {
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	body, err := io.ReadAll(r.Body)
	_ = r.Body.Close()
	var req mockReqBody
	if err != nil || json.Unmarshal(body, &req) != nil {
		http.Error(w, "invalid json", http.StatusBadRequest)
		return
	}
	model := req.Model
	if model == "" {
		model = "bench-upstream"
	}
	benchID := extractBracketTag(body, []byte("[bench_id:"))
	endpointAlias := defaultAlias
	if endpointAlias == "" {
		endpointAlias = "primary"
		if strings.HasPrefix(r.URL.Path, "/secondary/") {
			endpointAlias = "secondary"
		}
	}
	nFrames := m.defaultFrames
	if parsed, err := strconv.Atoi(extractBracketTag(body, []byte("[frames:"))); err == nil && parsed > 0 {
		nFrames = parsed
	}
	interval := m.defaultInterval
	if parsed, err := strconv.ParseFloat(extractBracketTag(body, []byte("[interval_ms:")), 64); err == nil && parsed >= 0 {
		interval = time.Duration(parsed * float64(time.Millisecond))
	}

	m.total.Add(1)
	m.enterInFlight()
	defer m.inFlight.Add(-1)
	attemptSeq := m.nextAttempt(benchID)
	ev := mockAttemptEvent{
		BenchID:        benchID,
		EndpointAlias:  endpointAlias,
		AttemptSeq:     attemptSeq,
		Model:          model,
		Stream:         req.Stream,
		ReceivedUnixUs: tRecv.UnixMicro(),
		FirstContentUs: -1,
		EndUs:          -1,
		Status:         http.StatusOK,
		Outcome:        "cancelled",
	}
	defer func() {
		if ev.EndUs < 0 {
			ev.EndUs = time.Since(tRecv).Microseconds()
		}
		m.recordAttempt(ev)
	}()

	ctx := r.Context()
	// Reserved synthetic IDs used only by the request correctness suite.
	switch {
	case strings.HasPrefix(benchID, "fault-down") || (strings.HasPrefix(benchID, "fault-fallback") && model == "bench-primary"):
		ev.Status = http.StatusServiceUnavailable
		ev.Outcome = "http_error"
		http.Error(w, "synthetic unavailable", http.StatusServiceUnavailable)
		return
	case strings.HasPrefix(benchID, "fault-client"):
		if !sleepCtx(ctx, 500*time.Millisecond) {
			m.disconnects.Add(1)
			ev.Status = 499
			ev.Outcome = "cancelled"
			return
		}
	case strings.HasPrefix(benchID, "fault-timeout"):
		if !sleepCtx(ctx, 2500*time.Millisecond) {
			m.disconnects.Add(1)
			ev.Status = 499
			ev.Outcome = "cancelled"
			return
		}
	case strings.HasPrefix(benchID, "fault-close"):
		if !sleepCtx(ctx, 250*time.Millisecond) {
			m.disconnects.Add(1)
			ev.Status = 499
			ev.Outcome = "cancelled"
			return
		}
	}
	if barrierSpec := extractBracketTag(body, []byte("[barrier:")); barrierSpec != "" {
		// Format: [barrier:<name>:<count>:<timeout_ms>]
		parts := strings.Split(barrierSpec, ":")
		if len(parts) == 3 {
			bTarget, err1 := strconv.Atoi(parts[1])
			bTimeoutMs, err2 := strconv.Atoi(parts[2])
			if err1 == nil && err2 == nil && bTarget > 0 && bTimeoutMs > 0 && bTimeoutMs <= 15000 {
				_, cancelled := m.getBarrier(parts[0], bTarget).wait(ctx, time.Duration(bTimeoutMs)*time.Millisecond)
				if cancelled {
					m.disconnects.Add(1)
					ev.Status = 499
					ev.Outcome = "cancelled"
					return
				}
			}
		}
	}
	if holdRaw := extractBracketTag(body, []byte("[hold_ms:")); holdRaw != "" {
		if holdMs, err := strconv.Atoi(holdRaw); err == nil && holdMs > 0 && holdMs <= 15000 {
			if !sleepCtx(ctx, time.Duration(holdMs)*time.Millisecond) {
				m.disconnects.Add(1)
				ev.Status = 499
				ev.Outcome = "cancelled"
				return
			}
		}
	}
	if !sleepCtx(ctx, m.defaultTTFT) {
		m.disconnects.Add(1)
		ev.Status = 499
		ev.Outcome = "cancelled"
		return
	}
	if !req.Stream {
		firstUs := time.Since(tRecv).Microseconds()
		m.recordTiming(benchID, firstUs)
		ev.FirstContentUs = firstUs
		ev.EndUs = firstUs
		ev.FramesSent = 1
		ev.PromptTokens = 16
		ev.CompletionTokens = 1
		ev.UsageReported = true
		ev.Outcome = "ok"
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintf(w, `{"id":"chatcmpl-bench","object":"chat.completion","created":0,"model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"[000000]"},"finish_reason":"stop"}],"usage":{"prompt_tokens":16,"completion_tokens":1,"total_tokens":17}}`, model)
		m.completed.Add(1)
		return
	}
	flusher, ok := w.(http.Flusher)
	if !ok {
		ev.Status = http.StatusInternalServerError
		ev.Outcome = "http_error"
		http.Error(w, "streaming unsupported", http.StatusInternalServerError)
		return
	}

	m.active.Add(1)
	defer m.active.Add(-1)
	w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	w.Header().Set("Cache-Control", "no-cache")
	w.WriteHeader(http.StatusOK)

	modelJSON, _ := json.Marshal(model)
	prefix := fmt.Sprintf(`data: {"id":"chatcmpl-bench","object":"chat.completion.chunk","created":0,"model":%s,"choices":[{"index":0,"delta":`, string(modelJSON))
	var buf bytes.Buffer
	buf.Grow(512)
	writeFlush := func() bool {
		if _, err := w.Write(buf.Bytes()); err != nil {
			m.disconnects.Add(1)
			return false
		}
		flusher.Flush()
		return true
	}

	buf.WriteString(prefix + `{"role":"assistant","content":""},"finish_reason":null}]}` + "\n\n" +
		prefix + `{"content":"[000000]"},"finish_reason":null}]}` + "\n\n")
	// Capture tFirst immediately before flushing frame 0 so mock upstream TTFT is causally
	// bounded above by the client's receipt timestamp even under loopback preemption.
	tFirst := time.Now()
	firstUs := tFirst.Sub(tRecv).Microseconds()
	if !writeFlush() {
		ev.Outcome = "cancelled"
		return
	}
	m.recordTiming(benchID, firstUs)
	ev.FirstContentUs = firstUs
	ev.FramesSent = 1

	var timer *time.Timer
	if interval > 0 && nFrames > 1 {
		timer = time.NewTimer(interval)
		defer timer.Stop()
	}
	for i := 1; i < nFrames; i++ {
		if interval > 0 {
			if wait := time.Until(tFirst.Add(time.Duration(i) * interval)); wait > 0 {
				if !timer.Stop() {
					select {
					case <-timer.C:
					default:
					}
				}
				timer.Reset(wait)
				select {
				case <-timer.C:
				case <-ctx.Done():
					m.disconnects.Add(1)
					ev.Outcome = "cancelled"
					return
				}
			} else if ctx.Err() != nil {
				m.disconnects.Add(1)
				ev.Outcome = "cancelled"
				return
			}
		} else if ctx.Err() != nil {
			m.disconnects.Add(1)
			ev.Outcome = "cancelled"
			return
		}
		buf.Reset()
		fmt.Fprintf(&buf, `%s{"content":"[%06d]"},"finish_reason":null}]}`+"\n\n", prefix, i)
		if !writeFlush() {
			ev.Outcome = "cancelled"
			return
		}
		ev.FramesSent = i + 1
	}

	buf.Reset()
	buf.WriteString(prefix + `{},"finish_reason":"stop"}]}` + "\n\n")
	if req.StreamOptions != nil && req.StreamOptions.IncludeUsage {
		fmt.Fprintf(&buf, `data: {"id":"chatcmpl-bench","object":"chat.completion.chunk","created":0,"model":%s,"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":%d,"total_tokens":%d}}`+"\n\n", string(modelJSON), nFrames, 16+nFrames)
		ev.PromptTokens = 16
		ev.CompletionTokens = nFrames
		ev.UsageReported = true
	}
	buf.WriteString("data: [DONE]\n\n")
	endUs := time.Since(tRecv).Microseconds()
	if writeFlush() {
		ev.EndUs = endUs
		ev.Outcome = "ok"
		m.completed.Add(1)
	}
}

func runMock(args []string) error {
	fs := flag.NewFlagSet("mock", flag.ContinueOnError)
	addr := fs.String("addr", "127.0.0.1:0", "listen address")
	addrFile := fs.String("addr-file", "", "bound host:port output file")
	secondaryAddr := fs.String("secondary-addr", "", "optional second loopback listen address for distinct fallback endpoint_id")
	secondaryAddrFile := fs.String("secondary-addr-file", "", "optional bound secondary host:port output file")
	ttftMs := fs.Float64("ttft-ms", 200.0, "simulated TTFT ms")
	intervalMs := fs.Float64("frame-interval-ms", 25.0, "frame interval ms")
	frames := fs.Int("frames", 400, "frames per stream")
	expectedModel := fs.String("expected-model", "bench-upstream", "model id")
	if err := fs.Parse(args); err != nil {
		return err
	}

	m := &mockServer{
		defaultTTFT:     time.Duration(*ttftMs * float64(time.Millisecond)),
		defaultInterval: time.Duration(*intervalMs * float64(time.Millisecond)),
		defaultFrames:   *frames,
		expectedModel:   *expectedModel,
		timings:         make(map[string]int64, 4096),
		attemptCounts:   make(map[string]int, 4096),
		events:          make([]mockAttemptEvent, 0, 4096),
	}
	writeJSON := func(w http.ResponseWriter, v any) {
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(v)
	}
	mux := http.NewServeMux()
	mux.HandleFunc("/health", func(w http.ResponseWriter, _ *http.Request) { writeJSON(w, map[string]string{"status": "ok"}) })
	modelsHandler := func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, map[string]any{"object": "list", "data": []map[string]string{{"id": m.expectedModel, "object": "model"}}})
	}
	mux.HandleFunc("/v1/models", modelsHandler)
	mux.HandleFunc("/models", modelsHandler)
	mux.HandleFunc("/v1/chat/completions", m.handleCompletions)
	mux.HandleFunc("/secondary/chat/completions", m.handleCompletions)
	mux.HandleFunc("/secondary/v1/chat/completions", m.handleCompletions)
	mux.HandleFunc("/chat/completions", m.handleCompletions)
	mux.HandleFunc("/__mock__/stats", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, mockStats{m.active.Load(), m.total.Load(), m.completed.Load(), m.disconnects.Load(), m.inFlight.Load(), m.peakInFlight.Load()})
	})
	mux.HandleFunc("/__mock__/reset", func(w http.ResponseWriter, _ *http.Request) {
		m.resetAll()
		writeJSON(w, map[string]bool{"ok": true})
	})
	mux.HandleFunc("/__mock__/events", func(w http.ResponseWriter, r *http.Request) {
		after := int64(0)
		if raw := r.URL.Query().Get("after"); raw != "" {
			if parsed, err := strconv.ParseInt(raw, 10, 64); err == nil && parsed > 0 {
				after = parsed
			}
		}
		evs, nextCur, dropped := m.eventsAfter(after)
		writeJSON(w, mockEventsResponse{
			Events:            evs,
			NextCursor:        nextCur,
			DroppedEvents:     dropped,
			ActiveStreams:     m.active.Load(),
			TotalRequests:     m.total.Load(),
			CompletedStreams:  m.completed.Load(),
			ClientDisconnects: m.disconnects.Load(),
		})
	})
	mux.HandleFunc("/__mock__/timings", func(w http.ResponseWriter, _ *http.Request) {
		t, d := m.swapTimings()
		evs, dev := m.swapEvents()
		writeJSON(w, mockTimingsResponse{t, d, evs, dev})
	})
	mux.HandleFunc("/__mock__/drain", func(w http.ResponseWriter, _ *http.Request) {
		t, d := m.swapTimings()
		evs, dev := m.swapEvents()
		writeJSON(w, mockDrainResponse{t, d, evs, dev, m.active.Load(), m.total.Swap(0), m.completed.Swap(0), m.disconnects.Swap(0), m.inFlight.Load(), m.peakInFlight.Swap(m.inFlight.Load())})
	})

	ln, err := net.Listen("tcp", *addr)
	if err != nil {
		return fmt.Errorf("listen %s: %w", *addr, err)
	}
	if *addrFile != "" {
		if err := os.WriteFile(*addrFile, []byte(ln.Addr().String()+"\n"), 0o600); err != nil {
			_ = ln.Close()
			return err
		}
	}
	srv := &http.Server{Handler: mux, ReadHeaderTimeout: 30 * time.Second, IdleTimeout: 120 * time.Second}
	var secSrv *http.Server
	if *secondaryAddr != "" {
		secLn, err := net.Listen("tcp", *secondaryAddr)
		if err != nil {
			_ = ln.Close()
			return fmt.Errorf("listen secondary %s: %w", *secondaryAddr, err)
		}
		if *secondaryAddrFile != "" {
			if err := os.WriteFile(*secondaryAddrFile, []byte(secLn.Addr().String()+"\n"), 0o600); err != nil {
				_ = secLn.Close()
				_ = ln.Close()
				return err
			}
		}
		secMux := http.NewServeMux()
		secMux.HandleFunc("/health", func(w http.ResponseWriter, _ *http.Request) { writeJSON(w, map[string]string{"status": "ok"}) })
		secMux.HandleFunc("/v1/models", modelsHandler)
		secMux.HandleFunc("/models", modelsHandler)
		secHandler := func(w http.ResponseWriter, r *http.Request) {
			m.handleCompletionsWithAlias(w, r, "secondary")
		}
		secMux.HandleFunc("/v1/chat/completions", secHandler)
		secMux.HandleFunc("/chat/completions", secHandler)
		secMux.HandleFunc("/secondary/chat/completions", secHandler)
		secMux.HandleFunc("/secondary/v1/chat/completions", secHandler)
		secSrv = &http.Server{Handler: secMux, ReadHeaderTimeout: 30 * time.Second, IdleTimeout: 120 * time.Second}
		go func() {
			_ = secSrv.Serve(secLn)
		}()
	}
	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	go func() {
		<-sigCh
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
		if secSrv != nil {
			_ = secSrv.Shutdown(ctx)
		}
	}()
	if err = srv.Serve(ln); errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}

// ---------------------------------------------------------------------------
// Subcommand: load
// ---------------------------------------------------------------------------

type pendingTTFT struct {
	clientUs int64
	reqInWin bool
}

type ttftPairer struct {
	mu                                     sync.Mutex
	pendingClient                          map[string]pendingTTFT
	pendingMock                            map[string]int64
	attemptCount                           map[string]int
	clientWin, addedWin, warmup            latencyHistogram
	droppedMock, droppedEvents             atomic.Int64
	negativeAddedWin, multiAttemptExcluded atomic.Int64
	minAddedWinUs                          int64
	hasNegativeAdded                       bool
	upstreamAttemptsTotal                  atomic.Int64
}

func newTTFTPairer() *ttftPairer {
	return &ttftPairer{
		pendingClient: make(map[string]pendingTTFT, 2048),
		pendingMock:   make(map[string]int64, 2048),
		attemptCount:  make(map[string]int, 2048),
	}
}

func (p *ttftPairer) RecordClient(id string, clientUs int64, reqInWin bool) {
	if reqInWin {
		p.clientWin.Record(float64(clientUs) / 1000.0)
	}
	p.mu.Lock()
	p.pendingClient[id] = pendingTTFT{clientUs, reqInWin}
	p.mu.Unlock()
}

func (p *ttftPairer) MergeMock(timings map[string]int64, dropped int64) {
	if dropped > 0 {
		p.droppedMock.Add(dropped)
	}
	if len(timings) == 0 {
		return
	}
	p.mu.Lock()
	for id, mockUs := range timings {
		p.attemptCount[id]++
		if p.attemptCount[id] == 1 {
			p.pendingMock[id] = mockUs
		} else {
			delete(p.pendingMock, id)
		}
		p.upstreamAttemptsTotal.Add(1)
	}
	p.mu.Unlock()
}

// MergeEvents incorporates a batch of non-destructive mock attempt events.
// dropped is the mock's cumulative dropped-event counter, so record its high-water mark
// instead of adding it on every poll tick.
func (p *ttftPairer) MergeEvents(events []mockAttemptEvent, dropped int64) {
	for dropped > 0 {
		cur := p.droppedEvents.Load()
		if dropped <= cur || p.droppedEvents.CompareAndSwap(cur, dropped) {
			break
		}
	}
	if len(events) == 0 {
		return
	}
	p.mu.Lock()
	for _, ev := range events {
		if ev.BenchID == "" {
			continue
		}
		p.upstreamAttemptsTotal.Add(1)
		p.attemptCount[ev.BenchID]++
		if p.attemptCount[ev.BenchID] == 1 && ev.FirstContentUs >= 0 {
			p.pendingMock[ev.BenchID] = ev.FirstContentUs
		} else if p.attemptCount[ev.BenchID] > 1 {
			delete(p.pendingMock, ev.BenchID)
		}
	}
	p.mu.Unlock()
}

// Finalize computes single-attempt Added TTFT after all mock attempts have been collected,
// excluding multi-attempt requests from single-attempt Added TTFT and preserving negative deltas.
func (p *ttftPairer) Finalize() {
	p.mu.Lock()
	defer p.mu.Unlock()
	for id, rec := range p.pendingClient {
		if p.attemptCount[id] > 1 {
			if rec.reqInWin {
				p.multiAttemptExcluded.Add(1)
			}
			continue
		}
		if mockUs, ok := p.pendingMock[id]; ok {
			p.recordAddedLocked(rec.clientUs-mockUs, rec.reqInWin)
		}
	}
	p.pendingClient = make(map[string]pendingTTFT)
	p.pendingMock = make(map[string]int64)
}

func (p *ttftPairer) recordAddedLocked(deltaUs int64, reqInWin bool) {
	if reqInWin {
		if deltaUs < 0 {
			p.negativeAddedWin.Add(1)
			if !p.hasNegativeAdded || deltaUs < p.minAddedWinUs {
				p.minAddedWinUs = deltaUs
				p.hasNegativeAdded = true
			}
		}
		p.addedWin.Record(float64(deltaUs) / 1000.0)
	} else {
		p.warmup.Record(float64(deltaUs) / 1000.0)
	}
}

type streamRecord struct {
	ID              string `json:"id"`
	Account         int    `json:"account"`
	WorkerIndex     int    `json:"worker_index"`
	Phase           string `json:"phase"`
	InWindowStart   bool   `json:"in_window_start"`
	StartUs         int64  `json:"start_us"`
	FirstUs         int64  `json:"first_us"`
	EndUs           int64  `json:"end_us"`
	FinishUnixUs    int64  `json:"finish_unix_us"`
	ClientTTFTUs    int64  `json:"client_ttft_us"`
	Status          int    `json:"status"`
	Result          string `json:"result"`
	ErrorReason     string `json:"error_reason,omitempty"`
	FramesSeen      int    `json:"frames_seen"`
	ExpectedFrames  int    `json:"expected_frames"`
	SawDone         bool   `json:"saw_done"`
	SawUsage        bool   `json:"saw_usage"`
	UsagePrompt     int    `json:"usage_prompt"`
	UsageCompletion int    `json:"usage_completion"`
	MissingFrames   int64  `json:"missing_frames"`
	DupFrames       int64  `json:"dup_frames"`
	OOOFrames       int64  `json:"ooo_frames"`
}

type loadTimelinePoint struct {
	ElapsedS      float64 `json:"elapsed_s"`
	ActiveStreams int64   `json:"active_streams"`
	WaitingTTFT   int64   `json:"waiting_ttft"`
	WindowFrames  int64   `json:"window_frames"`
	Started       int64   `json:"started"`
	Completed     int64   `json:"completed"`
	Errors        int64   `json:"errors"`
}

type integrityReport struct {
	MissingFrames            int64 `json:"missing_frames"`
	DuplicateFrames          int64 `json:"duplicate_frames"`
	OutOfOrderFrames         int64 `json:"out_of_order_frames"`
	TruncatedStreams         int64 `json:"truncated_streams"`
	StreamReadErrors         int64 `json:"stream_read_errors"`
	MissingUsageStreams      int64 `json:"missing_usage_streams"`
	UsageMismatchStreams     int64 `json:"usage_mismatch_streams"`
	TrailingAfterDoneStreams int64 `json:"trailing_after_done_streams"`
}

type workerLoadSummary struct {
	RequestsStarted  int64 `json:"requests_started"`
	StreamsCompleted int64 `json:"streams_completed"`
	WindowFrames     int64 `json:"window_frames"`
	ErrorCount       int64 `json:"error_count"`
	UniqueAccounts   int   `json:"unique_accounts"`
}

type loadReport struct {
	Concurrency                int                           `json:"concurrency"`
	TargetFramesPerSec         float64                       `json:"target_frames_per_sec"`
	DurationSec                float64                       `json:"duration_sec"`
	MeasuredWindowSec          float64                       `json:"measured_window_sec"`
	MeasuredWindowNs           int64                         `json:"measured_window_ns"`
	ActiveStreamNs             int64                         `json:"active_stream_ns"`
	RampSec                    float64                       `json:"ramp_sec"`
	DrainTimeoutSec            float64                       `json:"drain_timeout_sec"`
	ActualDrainSec             float64                       `json:"actual_drain_sec"`
	RequestsStarted            int64                         `json:"requests_started"`
	StreamsCompleted           int64                         `json:"streams_completed"`
	StreamsWithFirstToken      int64                         `json:"streams_with_first_token"`
	HTTPErrors                 int64                         `json:"http_errors"`
	NetErrors                  int64                         `json:"net_errors"`
	CorruptOrTruncatedStreams  int64                         `json:"corrupt_or_truncated_streams"`
	DrainTimedOut              int64                         `json:"drain_timed_out"`
	ErrorCount                 int64                         `json:"error_count"`
	ErrorRate                  float64                       `json:"error_rate"`
	WindowRequestsStarted      int64                         `json:"window_requests_started"`
	WindowStreamsCompleted     int64                         `json:"window_streams_completed"`
	WindowErrorCount           int64                         `json:"window_error_count"`
	WindowErrorRate            float64                       `json:"window_error_rate"`
	StatusCounts               map[string]int64              `json:"status_counts"`
	ErrorReasons               map[string]int64              `json:"error_reasons"`
	ValidRun                   bool                          `json:"valid_run"`
	InvalidReasons             []string                      `json:"invalid_reasons"`
	AvgActiveStreams           float64                       `json:"avg_active_streams"`
	ExactAvgActiveStreams      float64                       `json:"exact_avg_active_streams"`
	ActiveStreamSeconds        float64                       `json:"active_stream_seconds"`
	PeakActiveStreams          int64                         `json:"peak_active_streams"`
	AvgWaitingTTFT             float64                       `json:"avg_waiting_ttft"`
	PeakWaitingTTFT            int64                         `json:"peak_waiting_ttft"`
	WindowFrames               int64                         `json:"window_frames"`
	DeliveredFramesPerSec      float64                       `json:"delivered_frames_per_sec"`
	ClientTTFTMs               percentileSummary             `json:"client_ttft_ms"`
	AddedTTFTMs                percentileSummary             `json:"added_ttft_ms"`
	WarmupAddedTTFTMs          percentileSummary             `json:"warmup_added_ttft_ms"`
	AddedTTFTInWindowOnly      bool                          `json:"added_ttft_in_window_only"`
	NegativeAddedTTFTCount     int64                         `json:"negative_added_ttft_count"`
	MinAddedTTFTMs             *float64                      `json:"min_added_ttft_ms,omitempty"`
	MultiAttemptCount          int64                         `json:"multi_attempt_count"`
	UpstreamAttemptsTotal      int64                         `json:"upstream_attempts_total"`
	ITLMs                      percentileSummary             `json:"itl_ms"`
	MaxStallMs                 float64                       `json:"max_stall_ms"`
	Integrity                  integrityReport               `json:"integrity"`
	MockDroppedTimings         int64                         `json:"mock_dropped_timings"`
	MockDroppedEvents          int64                         `json:"mock_dropped_events"`
	MockAfterDrain             mockStats                     `json:"mock_after_drain"`
	Timeline                   []loadTimelinePoint           `json:"timeline,omitempty"`
	WindowTelemetry            json.RawMessage               `json:"window_telemetry,omitempty"`
	PostDrainTelemetry         json.RawMessage               `json:"post_drain_telemetry,omitempty"`
	ResetTelemetryByWorker     map[string]json.RawMessage    `json:"reset_telemetry_by_worker,omitempty"`
	WindowTelemetryByWorker    map[string]json.RawMessage    `json:"window_telemetry_by_worker,omitempty"`
	PostDrainTelemetryByWorker map[string]json.RawMessage    `json:"post_drain_telemetry_by_worker,omitempty"`
	TelemetryResetSkewMs       float64                       `json:"telemetry_reset_skew_ms,omitempty"`
	TelemetryBarrierSkewMs     float64                       `json:"telemetry_barrier_skew_ms,omitempty"`
	PerWorker                  map[string]*workerLoadSummary `json:"per_worker,omitempty"`
}

func parseTargetList(single, csv string) []string {
	raw := csv
	if strings.TrimSpace(raw) == "" {
		raw = single
	}
	var out []string
	for _, part := range strings.Split(raw, ",") {
		if trimmed := strings.TrimRight(strings.TrimSpace(part), "/"); trimmed != "" {
			out = append(out, trimmed)
		}
	}
	return out
}

func validateLoopbackOrigin(rawURL string) error {
	origin, err := http.NewRequest("GET", rawURL, nil)
	if err != nil || origin.URL.Scheme != "http" || origin.URL.Hostname() != "127.0.0.1" || origin.URL.Port() == "" || origin.URL.Path != "" || origin.URL.User != nil || origin.URL.RawQuery != "" {
		return errors.New("loopback origin required")
	}
	return nil
}

func gcdInt(a, b int) int {
	for b != 0 {
		a, b = b, a%b
	}
	if a < 0 {
		return -a
	}
	return a
}

// cycleStrideForWorkers finds the smallest s >= 0 such that gcd(K+s, W) == 1.
// With accountIdx = i % K kept IDENTICAL to single-worker (W=1) on every finite prefix,
// targetWorkerIndex(i, W, K) = (i + (i/K)*s) % W balances workers in every cycle AND
// rotates every account across all W workers without pinning even when gcd(K, W) > 1.
func cycleStrideForWorkers(workerCount, keyCount int) int {
	if workerCount <= 1 || keyCount <= 1 {
		return 0
	}
	for s := 0; s < workerCount; s++ {
		if gcdInt(keyCount+s, workerCount) == 1 {
			return s
		}
	}
	return 1
}

func targetWorkerIndex(seq, workerCount, keyCount int) int {
	if workerCount <= 1 {
		return 0
	}
	if keyCount <= 1 {
		return seq % workerCount
	}
	s := cycleStrideForWorkers(workerCount, keyCount)
	return (seq + (seq/keyCount)*s) % workerCount
}

func targetWorkerIndexForStream(slotID, streamSeq, workerCount, keyCount int) int {
	if workerCount <= 1 {
		return 0
	}
	base := targetWorkerIndex(slotID, workerCount, keyCount)
	return (base + (streamSeq - 1)) % workerCount
}

func readKeysFile(path string) ([]string, error) {
	if path == "" {
		return nil, nil
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var keys []string
	for _, line := range strings.Split(string(raw), "\n") {
		if t := strings.TrimSpace(line); t != "" {
			keys = append(keys, t)
		}
	}
	return keys, nil
}

func buildPromptPadding(targetBytes int) string {
	if targetBytes <= 64 {
		return ""
	}
	const unit = "HybridInference高并发流式压测上下文填充数据 benchmark padding text. "
	var b strings.Builder
	b.Grow(targetBytes)
	for b.Len() < targetBytes-64 {
		b.WriteString(unit)
	}
	s := b.String()
	if len(s) > targetBytes-64 {
		s = s[:targetBytes-64]
		for len(s) > 0 && (s[len(s)-1]&0xC0) == 0x80 {
			s = s[:len(s)-1]
		}
		if len(s) > 0 && s[len(s)-1] >= 0x80 {
			s = s[:len(s)-1]
		}
	}
	return s
}

func runDisconnectCheck(
	client *http.Client, targetURLs []string, mockURL, model string, keys []string, count, frames int, intervalMs float64,
) error {
	mockBase := strings.TrimRight(mockURL, "/")
	if mockBase != "" {
		if err := doJSON(client, http.MethodPost, mockBase+"/__mock__/drain", &mockDrainResponse{}); err != nil {
			return fmt.Errorf("pre-drain mock: %w", err)
		}
	}
	endpoints := make([]string, len(targetURLs))
	for i, u := range targetURLs {
		endpoints[i] = strings.TrimRight(u, "/") + "/v1/chat/completions"
	}
	var wg sync.WaitGroup
	var cancelled atomic.Int64
	var errMu sync.Mutex
	var errs []string
	addErr := func(msg string) { errMu.Lock(); errs = append(errs, msg); errMu.Unlock() }

	// Track one cancelled (workerIdx -> accountIdx) pair per worker for post-disconnect re-acquire verification.
	reacquireMu := sync.Mutex{}
	reacquireTargets := make(map[int]int)

	for i := 0; i < count; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
			defer cancel()
			targetIdx := targetWorkerIndex(idx, len(endpoints), len(keys))
			accountIdx := 0
			var key string
			if len(keys) > 0 {
				accountIdx = idx % len(keys)
				key = keys[accountIdx]
			}
			req, err := newStreamRequest(ctx, endpoints[targetIdx], key, model, fmt.Sprintf("disc-w%d-%d", targetIdx, idx), frames, intervalMs, "cancel check")
			if err != nil {
				addErr(err.Error())
				return
			}
			resp, err := client.Do(req)
			if err != nil {
				addErr(err.Error())
				return
			}
			defer resp.Body.Close()
			if resp.StatusCode != http.StatusOK {
				addErr(fmt.Sprintf("w%d:status=%d", targetIdx, resp.StatusCode))
				return
			}
			seen := 0
			_, _ = forEachSSEFrame(resp.Body, func(_ int) bool {
				if seen++; seen >= 3 {
					cancelled.Add(1)
					reacquireMu.Lock()
					if _, exists := reacquireTargets[targetIdx]; !exists {
						reacquireTargets[targetIdx] = accountIdx
					}
					reacquireMu.Unlock()
					cancel()
					_ = resp.Body.Close()
					return false
				}
				return true
			})
		}(i)
	}
	wg.Wait()

	tWait := time.Now()
	var stats mockStats
	for deadline := tWait.Add(3 * time.Second); ; time.Sleep(25 * time.Millisecond) {
		if err := doJSON(client, http.MethodGet, mockBase+"/__mock__/stats", &stats); err != nil {
			return fmt.Errorf("fetch mock stats: %w", err)
		}
		if stats.ActiveStreams == 0 || time.Now().After(deadline) {
			break
		}
	}
	drainElapsedMs := round3(float64(time.Since(tWait).Microseconds()) / 1000.0)

	// Verify same-account, same-worker slot re-acquire after disconnect.
	reacquireChecks := make([]map[string]any, 0, len(endpoints))
	reacquireAllOK := len(reacquireTargets) > 0
	for targetIdx := 0; targetIdx < len(endpoints); targetIdx++ {
		accountIdx, ok := reacquireTargets[targetIdx]
		if !ok {
			reacquireAllOK = false
			reacquireChecks = append(reacquireChecks, map[string]any{
				"worker_index": targetIdx,
				"account":      nil,
				"status":       0,
				"ok":           false,
				"error":        "no_cancelled_stream_on_worker",
			})
			continue
		}
		var key string
		if len(keys) > 0 {
			key = keys[accountIdx]
		}
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		req, err := newStreamRequest(ctx, endpoints[targetIdx], key, model, fmt.Sprintf("reacq-w%d-a%d", targetIdx, accountIdx), 1, 1.0, "reacquire check")
		entry := map[string]any{
			"worker_index": targetIdx,
			"account":      accountIdx,
			"status":       0,
			"ok":           false,
		}
		if err != nil {
			entry["error"] = err.Error()
			reacquireAllOK = false
		} else {
			resp, err := client.Do(req)
			if err != nil {
				entry["error"] = err.Error()
				reacquireAllOK = false
			} else {
				entry["status"] = resp.StatusCode
				sawDone, readErr := forEachSSEFrame(resp.Body, func(_ int) bool { return true })
				_ = resp.Body.Close()
				if resp.StatusCode == http.StatusOK && sawDone && readErr == nil {
					entry["ok"] = true
				} else {
					reacquireAllOK = false
					if readErr != nil {
						entry["error"] = readErr.Error()
					}
				}
			}
		}
		cancel()
		reacquireChecks = append(reacquireChecks, entry)
	}

	return json.NewEncoder(os.Stdout).Encode(map[string]any{
		"requested":               count,
		"cancelled_after_frame_2": int(cancelled.Load()),
		"drain_elapsed_ms":        drainElapsedMs,
		"upstream_released":       stats.ActiveStreams == 0 && int(cancelled.Load()) == count && stats.ClientDisconnects >= int64(count) && reacquireAllOK,
		"reacquire_all_ok":        reacquireAllOK,
		"reacquire_checks":        reacquireChecks,
		"mock_stats":              stats,
		"errors":                  errs,
	})
}

type loadState struct {
	client                     *http.Client
	endpoints                  []string
	model, padding             string
	idPrefix                   string
	concurrency, frames        int
	expectedPromptTokens       int
	intervalMs                 float64
	tMeasureStart, tMeasureEnd time.Time
	stopNewCtx, drainCtx       context.Context
	captureRecords             bool
	requireUsage               bool

	started, completed, withFirst, httpErrs, netErrs, corrupt, drainTO, errCnt atomic.Int64
	winStarted, winCompleted, winErrCnt                                        atomic.Int64
	active, waiting, winFrames, miss, dup, ooo, trunc, readErrs                atomic.Int64
	missingUsage, usageMismatch, trailingAfterDone                             atomic.Int64
	activeStreamNs                                                             atomic.Int64
	maxStallUs                                                                 atomic.Int64

	mapMu             sync.Mutex
	statusCounts      map[string]int64
	errorReasons      map[string]int64
	perWorker         map[int]*workerLoadSummary
	perWorkerAccounts map[int]map[int]struct{}
	pairer            *ttftPairer
	itlHist           latencyHistogram

	recordsMu sync.Mutex
	records   []streamRecord
}

func (s *loadState) updateMaxStall(us int64) {
	if us <= 0 {
		return
	}
	for {
		cur := s.maxStallUs.Load()
		if us <= cur || s.maxStallUs.CompareAndSwap(cur, us) {
			return
		}
	}
}

func (s *loadState) addRecord(rec streamRecord) {
	if !s.captureRecords {
		return
	}
	s.recordsMu.Lock()
	s.records = append(s.records, rec)
	s.recordsMu.Unlock()
}

func (s *loadState) recordErr(bucket *atomic.Int64, reqInWin bool, status, reason string) {
	bucket.Add(1)
	s.errCnt.Add(1)
	if reqInWin {
		s.winErrCnt.Add(1)
	}
	s.mapMu.Lock()
	if status != "" {
		s.statusCounts[status]++
	}
	if reason != "" {
		s.errorReasons[reason]++
	}
	s.mapMu.Unlock()
}

func (s *loadState) recordWorkerStart(targetIdx, accountIdx int) {
	s.mapMu.Lock()
	ws := s.perWorker[targetIdx]
	if ws == nil {
		ws = &workerLoadSummary{}
		s.perWorker[targetIdx] = ws
	}
	ws.RequestsStarted++
	accs := s.perWorkerAccounts[targetIdx]
	if accs == nil {
		accs = make(map[int]struct{})
		s.perWorkerAccounts[targetIdx] = accs
	}
	accs[accountIdx] = struct{}{}
	ws.UniqueAccounts = len(accs)
	s.mapMu.Unlock()
}

func (s *loadState) recordWorkerResult(targetIdx int, completed bool, winFrames int64) {
	s.mapMu.Lock()
	ws := s.perWorker[targetIdx]
	if ws == nil {
		ws = &workerLoadSummary{}
		s.perWorker[targetIdx] = ws
	}
	if completed {
		ws.StreamsCompleted++
	} else {
		ws.ErrorCount++
	}
	ws.WindowFrames += winFrames
	s.mapMu.Unlock()
}

func (s *loadState) executeOneStream(workerID, targetIdx, seq, accountIdx int, apiKey string) (stop bool) {
	benchID := fmt.Sprintf("%s-w%d-s%d", s.idPrefix, workerID, seq)
	tReqStart := time.Now()
	phase := "window"
	if tReqStart.Before(s.tMeasureStart) {
		phase = "ramp"
	} else if !tReqStart.Before(s.tMeasureEnd) {
		phase = "drain"
	}
	reqInWin := phase == "window"
	rec := streamRecord{
		ID:             benchID,
		Account:        accountIdx,
		WorkerIndex:    targetIdx,
		Phase:          phase,
		InWindowStart:  reqInWin,
		StartUs:        tReqStart.Sub(s.tMeasureStart).Microseconds(),
		FirstUs:        -1,
		ClientTTFTUs:   -1,
		ExpectedFrames: s.frames,
	}
	var streamWinFrames int64
	defer func() {
		now := time.Now()
		rec.EndUs = now.Sub(s.tMeasureStart).Microseconds()
		rec.FinishUnixUs = now.UnixMicro()
		s.recordWorkerResult(targetIdx, rec.Result == "ok", streamWinFrames)
		s.addRecord(rec)
	}()

	s.started.Add(1)
	s.recordWorkerStart(targetIdx, accountIdx)
	if reqInWin {
		s.winStarted.Add(1)
	}

	req, err := newStreamRequest(s.drainCtx, s.endpoints[targetIdx], apiKey, s.model, benchID, s.frames, s.intervalMs, s.padding)
	if err != nil {
		reason := "build_err:" + compactString(err.Error(), 120)
		rec.Result = "build_err"
		rec.ErrorReason = reason
		s.recordErr(&s.netErrs, reqInWin, "build_err", reason)
		return !sleepCtx(s.stopNewCtx, 25*time.Millisecond)
	}
	s.waiting.Add(1)
	resp, err := s.client.Do(req)
	if err != nil {
		s.waiting.Add(-1)
		if s.drainCtx.Err() != nil {
			rec.Result = "drain_timeout"
			rec.ErrorReason = "drain_timeout:headers"
			s.recordErr(&s.drainTO, reqInWin, "drain_timeout", "drain_timeout:headers")
			return true
		}
		reason := "net_err:" + compactString(err.Error(), 120)
		rec.Result = "transport"
		if errors.Is(err, context.DeadlineExceeded) {
			rec.Result = "timeout"
		}
		rec.ErrorReason = reason
		s.recordErr(&s.netErrs, reqInWin, "net_err", reason)
		return !sleepCtx(s.stopNewCtx, 25*time.Millisecond)
	}
	rec.Status = resp.StatusCode
	if resp.StatusCode != http.StatusOK {
		s.waiting.Add(-1)
		errBuf, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		_, _ = io.Copy(io.Discard, resp.Body)
		_ = resp.Body.Close()
		classified := classifyHTTPError(resp.StatusCode, errBuf)
		rec.ErrorReason = classified
		rec.Result = "http"
		lowerReason := strings.ToLower(classified + " " + string(errBuf))
		for _, val := range []string{"quota", "concurr", "budget", "database", "timeout", "rate limit", "unavailable", "service is busy"} {
			if strings.Contains(lowerReason, val) {
				if val == "timeout" {
					rec.Result = "http_timeout"
				} else {
					rec.Result = val
				}
				break
			}
		}
		s.recordErr(&s.httpErrs, reqInWin, strconv.Itoa(resp.StatusCode), classified)
		return !sleepCtx(s.stopNewCtx, 25*time.Millisecond)
	}
	s.mapMu.Lock()
	s.statusCounts["200"]++
	s.mapMu.Unlock()

	sawFirst, expectedNext, framesSeen := false, 0, 0
	var sMiss, sDup, sOOO int64
	var firstContentTime, prevTime time.Time
	sawDone, sawUsage, trailingAfterDone, promptTok, compTok, readErr := forEachSSEFrameWithUsage(resp.Body, func(idx int) bool {
		now := time.Now()
		inWin := !now.Before(s.tMeasureStart) && now.Before(s.tMeasureEnd)
		framesSeen++
		if !sawFirst {
			sawFirst = true
			firstContentTime = now
			s.waiting.Add(-1)
			s.active.Add(1)
			s.withFirst.Add(1)
			ttftUs := now.Sub(tReqStart).Microseconds()
			rec.FirstUs = now.Sub(s.tMeasureStart).Microseconds()
			rec.ClientTTFTUs = ttftUs
			s.pairer.RecordClient(benchID, ttftUs, reqInWin)
		} else if inWin {
			gapUs := now.Sub(prevTime).Microseconds()
			s.itlHist.Record(float64(gapUs) / 1000.0)
			s.updateMaxStall(gapUs)
		}
		if inWin {
			s.winFrames.Add(1)
			streamWinFrames++
		}
		prevTime = now
		switch {
		case idx == expectedNext:
			expectedNext++
		case idx > expectedNext:
			d := int64(idx - expectedNext)
			s.miss.Add(d)
			sMiss += d
			expectedNext = idx + 1
		case idx == expectedNext-1:
			s.dup.Add(1)
			sDup++
		default:
			s.ooo.Add(1)
			sOOO++
		}
		return true
	})
	streamEndTime := time.Now()
	_ = resp.Body.Close()
	if sawFirst {
		s.active.Add(-1)
		overlapStart := firstContentTime
		if overlapStart.Before(s.tMeasureStart) {
			overlapStart = s.tMeasureStart
		}
		overlapEnd := streamEndTime
		if overlapEnd.After(s.tMeasureEnd) {
			overlapEnd = s.tMeasureEnd
		}
		if overlapEnd.After(overlapStart) {
			s.activeStreamNs.Add(overlapEnd.Sub(overlapStart).Nanoseconds())
		}
		if !prevTime.IsZero() && prevTime.Before(s.tMeasureEnd) {
			endSilence := streamEndTime.Sub(prevTime).Microseconds()
			if !sawDone || expectedNext != s.frames {
				s.updateMaxStall(endSilence)
			}
		}
	} else {
		s.waiting.Add(-1)
	}
	rec.FramesSeen = framesSeen
	rec.SawDone = sawDone
	rec.SawUsage = sawUsage
	rec.UsagePrompt = promptTok
	rec.UsageCompletion = compTok
	rec.MissingFrames = sMiss
	rec.DupFrames = sDup
	rec.OOOFrames = sOOO

	switch {
	case s.drainCtx.Err() != nil && (readErr != nil || !sawDone || expectedNext != s.frames):
		rec.Result = "drain_timeout"
		rec.ErrorReason = "drain_timeout:stream"
		s.recordErr(&s.drainTO, reqInWin, "drain_timeout", "drain_timeout:stream")
		return true
	case readErr != nil:
		reason := "stream_err:" + compactString(readErr.Error(), 120)
		rec.Result = "read"
		rec.ErrorReason = reason
		s.readErrs.Add(1)
		s.recordErr(&s.corrupt, reqInWin, "stream_err", reason)
	case !sawDone || expectedNext != s.frames:
		reason := fmt.Sprintf("truncated:saw_done=%t,frames=%d/%d", sawDone, expectedNext, s.frames)
		rec.Result = "truncated"
		rec.ErrorReason = reason
		s.trunc.Add(1)
		s.recordErr(&s.corrupt, reqInWin, "", reason)
	case sMiss > 0 || sDup > 0 || sOOO > 0:
		reason := fmt.Sprintf("corrupt:missing=%d,dup=%d,ooo=%d", sMiss, sDup, sOOO)
		rec.Result = "corrupt"
		rec.ErrorReason = reason
		s.recordErr(&s.corrupt, reqInWin, "", reason)
	case trailingAfterDone:
		rec.Result = "corrupt"
		rec.ErrorReason = "trailing_data_after_done"
		s.trailingAfterDone.Add(1)
		s.recordErr(&s.corrupt, reqInWin, "trailing_after_done", "trailing_data_after_done")
	case s.requireUsage && !sawUsage:
		rec.Result = "missing_usage"
		rec.ErrorReason = "missing_usage"
		s.missingUsage.Add(1)
		s.recordErr(&s.corrupt, reqInWin, "missing_usage", "missing_usage")
	case s.requireUsage && (promptTok <= 0 || (s.expectedPromptTokens > 0 && promptTok != s.expectedPromptTokens) || compTok != s.frames):
		reason := fmt.Sprintf("usage_mismatch:prompt=%d,expected_prompt=%d,completion=%d,expected_frames=%d", promptTok, s.expectedPromptTokens, compTok, s.frames)
		rec.Result = "usage_mismatch"
		rec.ErrorReason = reason
		s.usageMismatch.Add(1)
		s.recordErr(&s.corrupt, reqInWin, "usage_mismatch", reason)
	default:
		rec.Result = "ok"
		s.completed.Add(1)
		if reqInWin {
			s.winCompleted.Add(1)
		}
	}
	return false
}

func runLoad(args []string) error {
	fs := flag.NewFlagSet("load", flag.ContinueOnError)
	targetURL := fs.String("url", "", "gateway or mock base URL")
	targetURLsCSV := fs.String("urls", "", "comma-separated gateway base URLs for multi-worker ports mode")
	mockURL := fs.String("mock-url", "", "mock provider URL for paired TTFT")
	telemetryURL := fs.String("telemetry-url", "", "optional gateway URL for synchronized telemetry")
	telemetryURLsCSV := fs.String("telemetry-urls", "", "comma-separated gateway URLs for synchronized multi-worker telemetry")
	model := fs.String("model", "bench-chat", "model id")
	keysFile := fs.String("keys-file", "", "optional API keys file")
	prefix := fs.String("prefix", "", "optional unique ASCII prefix for bench_id")
	recordsFile := fs.String("records-file", "", "optional path to write per-request outcome JSON")
	mockEventsFile := fs.String("mock-events-file", "", "optional path to write mock attempt events JSON")
	requireUsage := fs.Bool("require-usage", true, "require final SSE usage chunk matching delivered frames")
	expectedPromptTokens := fs.Int("expected-prompt-tokens", 16, "expected prompt_tokens in SSE usage (0 disables exact prompt check)")
	concurrency := fs.Int("concurrency", 1, "concurrent streaming workers")
	frames := fs.Int("frames", 400, "numbered content frames per stream")
	intervalMs := fs.Float64("frame-interval-ms", 25.0, "frame interval ms")
	rampSec := fs.Float64("ramp-sec", 5.0, "staggered ramp-up seconds")
	durationSec := fs.Float64("duration-sec", 12.0, "steady-state measurement seconds")
	drainTimeoutSec := fs.Float64("drain-timeout-sec", 0.0, "max graceful drain seconds (0=auto)")
	promptBytes := fs.Int("prompt-bytes", 256, "approximate prompt bytes")
	disconnectCount := fs.Int("disconnect-count", 0, "if >0, run disconnect check instead of load")
	if err := fs.Parse(args); err != nil {
		return err
	}
	targetBases := parseTargetList(*targetURL, *targetURLsCSV)
	if len(targetBases) == 0 {
		return errors.New("--url or --urls is required")
	}
	if *prefix != "" && (!isValidBenchID(*prefix) || len(*prefix) > 64) {
		return errors.New("--prefix must be 1..64 visible ASCII characters")
	}
	keys, err := readKeysFile(*keysFile)
	if err != nil {
		return err
	}

	client := &http.Client{
		Transport: &http.Transport{
			Proxy: nil, MaxIdleConns: 20000, MaxIdleConnsPerHost: 20000,
			IdleConnTimeout: 120 * time.Second, ResponseHeaderTimeout: 30 * time.Second,
			DisableCompression: true, ForceAttemptHTTP2: false,
			DialContext: (&net.Dialer{Timeout: 15 * time.Second, KeepAlive: 60 * time.Second}).DialContext,
		},
	}
	defer client.CloseIdleConnections()
	if *disconnectCount > 0 {
		return runDisconnectCheck(client, targetBases, *mockURL, *model, keys, *disconnectCount, *frames, *intervalMs)
	}

	mockBase := strings.TrimRight(*mockURL, "/")
	telBases := parseTargetList(*telemetryURL, *telemetryURLsCSV)
	if mockBase != "" {
		if err := doJSON(client, http.MethodPost, mockBase+"/__mock__/reset", nil); err != nil {
			if err := doJSON(client, http.MethodPost, mockBase+"/__mock__/drain", &mockDrainResponse{}); err != nil {
				return fmt.Errorf("pre-reset mock: %w", err)
			}
		}
	}
	effectiveDrain := *drainTimeoutSec
	if effectiveDrain <= 0 {
		effectiveDrain = math.Max(15.0, 3.0*(0.2+float64(*frames)*(*intervalMs)/1000.0)+10.0)
	}
	ctrl := &http.Client{
		Timeout:   15 * time.Second,
		Transport: &http.Transport{Proxy: nil, DisableCompression: true, ForceAttemptHTTP2: false},
	}
	defer ctrl.CloseIdleConnections()

	resetAllTelemetry := func() (map[string]json.RawMessage, float64, error) {
		if len(telBases) == 0 {
			return nil, 0, nil
		}
		t0 := time.Now()
		var wg sync.WaitGroup
		raws := make([]json.RawMessage, len(telBases))
		errs := make([]string, len(telBases))
		for idx, base := range telBases {
			wg.Add(1)
			go func(i int, u string) {
				defer wg.Done()
				if err := doJSON(ctrl, http.MethodPost, u+"/__bench__/reset", &raws[i]); err != nil {
					errs[i] = fmt.Sprintf("w%d:%v", i, err)
				}
			}(idx, base)
		}
		wg.Wait()
		skewMs := round3(float64(time.Since(t0).Microseconds()) / 1000.0)
		out := make(map[string]json.RawMessage, len(telBases))
		var nonEmpty []string
		for i := range telBases {
			wid := fmt.Sprintf("w%d", i)
			if errs[i] != "" {
				nonEmpty = append(nonEmpty, errs[i])
			} else {
				out[wid] = raws[i]
			}
		}
		if len(nonEmpty) > 0 {
			return out, skewMs, errors.New(strings.Join(nonEmpty, "; "))
		}
		return out, skewMs, nil
	}

	snapshotAllTelemetry := func() (map[string]json.RawMessage, float64, error) {
		if len(telBases) == 0 {
			return nil, 0, nil
		}
		t0 := time.Now()
		var wg sync.WaitGroup
		raws := make([]json.RawMessage, len(telBases))
		errs := make([]string, len(telBases))
		for idx, base := range telBases {
			wg.Add(1)
			go func(i int, u string) {
				defer wg.Done()
				if err := doJSON(ctrl, http.MethodGet, u+"/__bench__/telemetry", &raws[i]); err != nil {
					errs[i] = fmt.Sprintf("w%d:%v", i, err)
				}
			}(idx, base)
		}
		wg.Wait()
		skewMs := round3(float64(time.Since(t0).Microseconds()) / 1000.0)
		out := make(map[string]json.RawMessage, len(telBases))
		var nonEmpty []string
		for i := range telBases {
			wid := fmt.Sprintf("w%d", i)
			if errs[i] != "" {
				nonEmpty = append(nonEmpty, errs[i])
			} else {
				out[wid] = raws[i]
			}
		}
		if len(nonEmpty) > 0 {
			return out, skewMs, errors.New(strings.Join(nonEmpty, "; "))
		}
		return out, skewMs, nil
	}

	rampDur := time.Duration(*rampSec * float64(time.Second))
	measureDur := time.Duration(*durationSec * float64(time.Second))
	drainDur := time.Duration(effectiveDrain * float64(time.Second))
	var telResetErr, telSnapErr error
	var resetTelByWorker map[string]json.RawMessage
	var resetSkewMs float64
	if len(telBases) > 0 && rampDur == 0 {
		resetTelByWorker, resetSkewMs, telResetErr = resetAllTelemetry()
	}

	tStart := time.Now()
	tMeasureStart, tMeasureEnd := tStart.Add(rampDur), tStart.Add(rampDur+measureDur)
	stopNewCtx, stopNewCancel := context.WithDeadline(context.Background(), tMeasureEnd)
	defer stopNewCancel()
	drainCtx, drainCancel := context.WithDeadline(context.Background(), tMeasureEnd.Add(drainDur))
	defer drainCancel()

	idPrefix := *prefix
	if idPrefix == "" {
		runTag := strconv.FormatInt(time.Now().UnixNano()%1_000_000_000, 36)
		idPrefix = fmt.Sprintf("s%s-c%d", runTag, *concurrency)
	}

	endpoints := make([]string, len(targetBases))
	for i, base := range targetBases {
		endpoints[i] = base + "/v1/chat/completions"
	}

	st := &loadState{
		client:               client,
		endpoints:            endpoints,
		model:                *model,
		padding:              buildPromptPadding(*promptBytes),
		idPrefix:             idPrefix,
		concurrency:          *concurrency,
		frames:               *frames,
		expectedPromptTokens: *expectedPromptTokens,
		intervalMs:           *intervalMs,
		tMeasureStart:        tMeasureStart,
		tMeasureEnd:          tMeasureEnd,
		stopNewCtx:           stopNewCtx,
		drainCtx:             drainCtx,
		captureRecords:       *recordsFile != "",
		requireUsage:         *requireUsage,
		statusCounts:         make(map[string]int64),
		errorReasons:         make(map[string]int64),
		perWorker:            make(map[int]*workerLoadSummary, len(endpoints)),
		perWorkerAccounts:    make(map[int]map[int]struct{}, len(endpoints)),
		pairer:               newTTFTPairer(),
		records:              make([]streamRecord, 0, 256),
	}

	var windowTel json.RawMessage
	var windowTelByWorker map[string]json.RawMessage
	var barrierSkewMs float64
	var bgWG sync.WaitGroup
	var actualMeasureDurNs atomic.Int64
	if len(telBases) > 0 {
		bgWG.Add(1)
		go func() {
			defer bgWG.Done()
			if rampDur > 0 {
				time.Sleep(time.Until(tMeasureStart))
				resetTelByWorker, resetSkewMs, telResetErr = resetAllTelemetry()
			}
			time.Sleep(time.Until(tMeasureEnd))
			actualMeasureDurNs.Store(time.Since(tMeasureStart).Nanoseconds())
			windowTelByWorker, barrierSkewMs, telSnapErr = snapshotAllTelemetry()
			if len(telBases) == 1 {
				windowTel = windowTelByWorker["w0"]
			}
		}()
	}

	var mockEventsMu sync.Mutex
	var collectedMockEvents []mockAttemptEvent
	var mockCursor int64
	pollMockOnce := func() error {
		if mockBase == "" {
			return nil
		}
		var evResp mockEventsResponse
		if err := doJSON(ctrl, http.MethodGet, fmt.Sprintf("%s/__mock__/events?after=%d", mockBase, mockCursor), &evResp); err == nil {
			mockCursor = evResp.NextCursor
			st.pairer.MergeEvents(evResp.Events, evResp.DroppedEvents)
			if *mockEventsFile != "" && len(evResp.Events) > 0 {
				mockEventsMu.Lock()
				collectedMockEvents = append(collectedMockEvents, evResp.Events...)
				mockEventsMu.Unlock()
			}
			return nil
		}
		var tr mockTimingsResponse
		if err := doJSON(ctrl, http.MethodPost, mockBase+"/__mock__/timings", &tr); err != nil {
			return err
		}
		st.pairer.MergeMock(tr.TimingsUs, tr.DroppedTimings)
		return nil
	}

	pairStop := make(chan struct{})
	if mockBase != "" {
		bgWG.Add(1)
		go func() {
			defer bgWG.Done()
			ticker := time.NewTicker(2 * time.Second)
			defer ticker.Stop()
			for {
				select {
				case <-ticker.C:
					_ = pollMockOnce()
				case <-pairStop:
					return
				}
			}
		}()
	}

	var sumA, sumW, sampleCnt, peakActive, peakWaiting int64
	var timelinePoints []loadTimelinePoint
	bgWG.Add(1)
	go func() {
		defer bgWG.Done()
		ticker := time.NewTicker(100 * time.Millisecond)
		defer ticker.Stop()
		nextTimelineSec := 1.0
		for {
			select {
			case now := <-ticker.C:
				if now.Before(tMeasureStart) {
					continue
				}
				if !now.Before(tMeasureEnd) {
					actualMeasureDurNs.CompareAndSwap(0, now.Sub(tMeasureStart).Nanoseconds())
					return
				}
				a, w := st.active.Load(), st.waiting.Load()
				sumA, sumW, sampleCnt = sumA+a, sumW+w, sampleCnt+1
				peakActive, peakWaiting = max(peakActive, a), max(peakWaiting, w)
				elapsed := now.Sub(tMeasureStart).Seconds()
				if elapsed >= nextTimelineSec {
					timelinePoints = append(timelinePoints, loadTimelinePoint{
						ElapsedS:      round3(elapsed),
						ActiveStreams: a,
						WaitingTTFT:   w,
						WindowFrames:  st.winFrames.Load(),
						Started:       st.winStarted.Load(),
						Completed:     st.winCompleted.Load(),
						Errors:        st.winErrCnt.Load(),
					})
					nextTimelineSec += 1.0
				}
			case <-stopNewCtx.Done():
				return
			}
		}
	}()

	var wg sync.WaitGroup
	for w := 0; w < *concurrency; w++ {
		wg.Add(1)
		go func(workerID int) {
			defer wg.Done()
			if rampDur > 0 && *concurrency > 1 {
				if !sleepCtx(stopNewCtx, time.Duration(int64(workerID)*int64(rampDur)/int64(*concurrency))) {
					return
				}
			}
			accountIdx := 0
			var key string
			if len(keys) > 0 {
				accountIdx = workerID % len(keys)
				key = keys[accountIdx]
			}
			for seq := 1; time.Now().Before(tMeasureEnd); seq++ {
				targetIdx := targetWorkerIndexForStream(workerID, seq, len(endpoints), len(keys))
				if st.executeOneStream(workerID, targetIdx, seq, accountIdx, key) {
					return
				}
			}
		}(w)
	}

	wg.Wait()
	actualDrainSec := round3(math.Max(0.0, time.Since(tMeasureEnd).Seconds()))
	close(pairStop)
	bgWG.Wait()

	var postDrainTel json.RawMessage
	var postDrainTelByWorker map[string]json.RawMessage
	if len(telBases) > 0 {
		postDrainTelByWorker, _, _ = snapshotAllTelemetry()
		if len(telBases) == 1 {
			postDrainTel = postDrainTelByWorker["w0"]
		}
	}
	time.Sleep(150 * time.Millisecond)
	var mockAfter mockStats
	if mockBase != "" {
		if err := pollMockOnce(); err != nil {
			return fmt.Errorf("post-drain mock events: %w", err)
		}
		if err := doJSON(client, http.MethodGet, mockBase+"/__mock__/stats", &mockAfter); err != nil {
			return fmt.Errorf("post-drain mock stats: %w", err)
		}
	}
	st.pairer.Finalize()

	if *recordsFile != "" {
		raw, err := json.Marshal(st.records)
		if err != nil {
			return fmt.Errorf("marshal records: %w", err)
		}
		if err := os.WriteFile(*recordsFile, raw, 0o600); err != nil {
			return fmt.Errorf("write records file: %w", err)
		}
	}
	if *mockEventsFile != "" {
		if collectedMockEvents == nil {
			collectedMockEvents = []mockAttemptEvent{}
		}
		raw, err := json.Marshal(collectedMockEvents)
		if err != nil {
			return fmt.Errorf("marshal mock events: %w", err)
		}
		if err := os.WriteFile(*mockEventsFile, raw, 0o600); err != nil {
			return fmt.Errorf("write mock events file: %w", err)
		}
	}

	started, completed, errCnt := st.started.Load(), st.completed.Load(), st.errCnt.Load()
	winStarted, winCompleted, winErrCnt := st.winStarted.Load(), st.winCompleted.Load(), st.winErrCnt.Load()
	drainTO := st.drainTO.Load()
	droppedTimings := st.pairer.droppedMock.Load()
	droppedEvents := st.pairer.droppedEvents.Load()
	negAdded := st.pairer.negativeAddedWin.Load()
	multiAttempt := st.pairer.multiAttemptExcluded.Load()
	upstreamTotal := st.pairer.upstreamAttemptsTotal.Load()
	clientTTFT, addedTTFT := st.pairer.clientWin.Summary(), st.pairer.addedWin.Summary()

	var minAddedMs *float64
	if st.pairer.hasNegativeAdded {
		v := round3(float64(st.pairer.minAddedWinUs) / 1000.0)
		minAddedMs = &v
	}

	// Use one single monotonic half-open window [tMeasureStart, tMeasureEnd) consistently for
	// window_frames, active_stream_ns, delivered_frames_per_sec, and exact_avg_active_streams.
	windowNs := tMeasureEnd.Sub(tMeasureStart).Nanoseconds()
	if windowNs <= 0 {
		windowNs = actualMeasureDurNs.Load()
	}
	measuredWinSec := float64(windowNs) / 1e9
	activeStreamNs := st.activeStreamNs.Load()
	activeStreamSec := float64(activeStreamNs) / 1e9
	exactAvgActive := 0.0
	if windowNs > 0 {
		exactAvgActive = float64(activeStreamNs) / float64(windowNs)
	}

	invalid := make([]string, 0)
	for _, chk := range []struct {
		bad bool
		msg string
	}{
		{completed == 0, "zero_completed_streams"},
		{winStarted == 0, "zero_window_requests_started"},
		{winCompleted == 0, "zero_window_completed_streams"},
		{clientTTFT.Count == 0, "zero_window_ttft_samples"},
		{mockBase != "" && addedTTFT.Count == 0 && multiAttempt == 0, "zero_paired_window_ttft_samples"},
		{drainTO > 0, fmt.Sprintf("drain_timed_out=%d", drainTO)},
		{droppedTimings > 0, fmt.Sprintf("mock_dropped_timings=%d", droppedTimings)},
		{droppedEvents > 0, fmt.Sprintf("mock_dropped_events=%d", droppedEvents)},
		{negAdded > 0, fmt.Sprintf("negative_added_ttft=%d", negAdded)},
		{started != completed+errCnt, fmt.Sprintf("request_accounting_mismatch:started=%d,completed=%d,errors=%d", started, completed, errCnt)},
	} {
		if chk.bad {
			invalid = append(invalid, chk.msg)
		}
	}
	if telResetErr != nil {
		invalid = append(invalid, "telemetry_reset_failed:"+compactString(telResetErr.Error(), 120))
	}
	if telSnapErr != nil {
		invalid = append(invalid, "telemetry_snapshot_failed:"+compactString(telSnapErr.Error(), 120))
	} else if len(telBases) > 0 {
		for i := range telBases {
			wid := fmt.Sprintf("w%d", i)
			trimmedTel := bytes.TrimSpace(windowTelByWorker[wid])
			if len(trimmedTel) == 0 || trimmedTel[0] != '{' {
				invalid = append(invalid, fmt.Sprintf("telemetry_snapshot_invalid:%s", wid))
			}
		}
	}

	perWorkerOut := make(map[string]*workerLoadSummary, len(endpoints))
	st.mapMu.Lock()
	for i := range endpoints {
		wid := fmt.Sprintf("w%d", i)
		if ws := st.perWorker[i]; ws != nil {
			cp := *ws
			perWorkerOut[wid] = &cp
		} else {
			perWorkerOut[wid] = &workerLoadSummary{}
		}
	}
	st.mapMu.Unlock()

	ratio := func(num, den int64) float64 {
		if den <= 0 {
			return 0
		}
		return round4(float64(num) / float64(den))
	}
	var avgActive, avgWait, deliveredFPS, targetFPS float64
	if sampleCnt > 0 {
		avgActive, avgWait = round3(float64(sumA)/float64(sampleCnt)), round3(float64(sumW)/float64(sampleCnt))
	}
	if windowNs > 0 {
		deliveredFPS = float64(st.winFrames.Load()) * 1e9 / float64(windowNs)
	}
	if *intervalMs > 0 {
		targetFPS = round3(float64(*concurrency) * (1000.0 / *intervalMs))
	}

	return json.NewEncoder(os.Stdout).Encode(loadReport{
		Concurrency: *concurrency, TargetFramesPerSec: targetFPS,
		DurationSec: *durationSec, MeasuredWindowSec: measuredWinSec,
		MeasuredWindowNs: windowNs, ActiveStreamNs: activeStreamNs,
		RampSec: *rampSec, DrainTimeoutSec: round3(effectiveDrain), ActualDrainSec: actualDrainSec,
		RequestsStarted: started, StreamsCompleted: completed, StreamsWithFirstToken: st.withFirst.Load(),
		HTTPErrors: st.httpErrs.Load(), NetErrors: st.netErrs.Load(), CorruptOrTruncatedStreams: st.corrupt.Load(),
		DrainTimedOut: drainTO, ErrorCount: errCnt, ErrorRate: ratio(errCnt, started),
		WindowRequestsStarted: winStarted, WindowStreamsCompleted: winCompleted,
		WindowErrorCount: winErrCnt, WindowErrorRate: ratio(winErrCnt, winStarted),
		StatusCounts: st.statusCounts, ErrorReasons: st.errorReasons,
		ValidRun: len(invalid) == 0, InvalidReasons: invalid,
		AvgActiveStreams: avgActive, ExactAvgActiveStreams: exactAvgActive, ActiveStreamSeconds: activeStreamSec,
		PeakActiveStreams: peakActive, AvgWaitingTTFT: avgWait, PeakWaitingTTFT: peakWaiting,
		WindowFrames: st.winFrames.Load(), DeliveredFramesPerSec: deliveredFPS,
		ClientTTFTMs: clientTTFT, AddedTTFTMs: addedTTFT, WarmupAddedTTFTMs: st.pairer.warmup.Summary(),
		AddedTTFTInWindowOnly: true, NegativeAddedTTFTCount: negAdded, MinAddedTTFTMs: minAddedMs,
		MultiAttemptCount: multiAttempt, UpstreamAttemptsTotal: upstreamTotal,
		ITLMs: st.itlHist.Summary(), MaxStallMs: round3(float64(st.maxStallUs.Load()) / 1000.0),
		Integrity:          integrityReport{st.miss.Load(), st.dup.Load(), st.ooo.Load(), st.trunc.Load(), st.readErrs.Load(), st.missingUsage.Load(), st.usageMismatch.Load(), st.trailingAfterDone.Load()},
		MockDroppedTimings: droppedTimings, MockDroppedEvents: droppedEvents,
		MockAfterDrain: mockAfter, Timeline: timelinePoints,
		WindowTelemetry: windowTel, PostDrainTelemetry: postDrainTel,
		ResetTelemetryByWorker:  resetTelByWorker,
		WindowTelemetryByWorker: windowTelByWorker, PostDrainTelemetryByWorker: postDrainTelByWorker,
		TelemetryResetSkewMs: resetSkewMs, TelemetryBarrierSkewMs: barrierSkewMs, PerWorker: perWorkerOut,
	})
}

func runVersion() error {
	return json.NewEncoder(os.Stdout).Encode(map[string]string{
		"build_version": engineBuildVersion,
		"source_sha256": engineSourceSHA256,
		"git_commit":    engineGitCommit,
		"go_version":    runtime.Version(),
		"goos":          runtime.GOOS,
		"goarch":        runtime.GOARCH,
	})
}

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: gateway_bench_engine <mock|load|requests|version> [flags]")
		os.Exit(2)
	}
	var err error
	switch os.Args[1] {
	case "mock":
		err = runMock(os.Args[2:])
	case "requests":
		err = runRequests(os.Args[2:])
	case "load":
		err = runLoad(os.Args[2:])
	case "version":
		err = runVersion()
	default:
		err = fmt.Errorf("unknown subcommand %q (expected mock, load, requests or version)", os.Args[1])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		os.Exit(1)
	}
}

// Keep one compact record per planned slot, including shed arrivals. Emit only
// after the last response, so the reporter cannot throttle the scheduler.
type arrival struct {
	ID                        string
	Account                   int
	WorkerIndex               int   `json:"WorkerIndex"`
	Plan, Dispatch, Sent, End int64 // microseconds relative to window start
	FirstContent              int64 `json:"FirstContent,omitempty"` // microseconds relative to window start at first content frame (or JSON body complete)
	Finish                    int64 // Unix microseconds for matching gateway persistence
	Status                    int
	Result                    string
	Active                    int
	FramesSeen                int  `json:"FramesSeen,omitempty"`
	SawDone                   bool `json:"SawDone,omitempty"`
	SawUsage                  bool `json:"SawUsage,omitempty"`
	UsagePrompt               int  `json:"UsagePrompt,omitempty"`
	UsageCompletion           int  `json:"UsageCompletion,omitempty"`
}

type requestsMeta struct {
	WindowStartUnixUs   int64          `json:"window_start_unix_us"`
	WindowEndUnixUs     int64          `json:"window_end_unix_us"`
	ConfiguredWindowSec float64        `json:"configured_window_sec"`
	MeasuredWindowUs    int64          `json:"measured_window_us"`
	MeasuredWindowSec   float64        `json:"measured_window_sec"`
	NetworkDrainUs      int64          `json:"network_drain_us"`
	NetworkDrainSec     float64        `json:"network_drain_sec"`
	PlannedCount        int            `json:"planned_count"`
	SentInWindow        int            `json:"sent_in_window"`
	CompletedInWindow   int            `json:"completed_in_window"`
	LateSentCount       int            `json:"late_sent_count"`
	PerWorkerCounts     map[string]int `json:"per_worker_counts,omitempty"`
}

func runRequests(args []string) error {
	fs := flag.NewFlagSet("requests", flag.ContinueOnError)
	url := fs.String("url", "", "loopback HTTP origin")
	urlsCSV := fs.String("urls", "", "comma-separated loopback HTTP origins for multi-worker ports mode")
	model := fs.String("model", "bench-chat", "model")
	path := fs.String("keys", "", "synthetic keys")
	prefix := fs.String("prefix", "bench", "trial ID")
	metaFile := fs.String("meta-file", "", "optional path to write Go window and drain timing metadata JSON")
	requireUsage := fs.Bool("require-usage", true, "require final usage matching expected prompt/completion tokens")
	rate := fs.Int("rate", 100, "scheduled arrivals per second")
	seconds := fs.Int("seconds", 60, "window")
	maxActive := fs.Int("limit", 1024, "drop arrivals at this in-flight bound")
	frames := fs.Int("frames", 0, "numbered content frames, zero selects JSON")
	size := fs.Int("size", 1024, "prompt bytes")
	timeout := fs.Int("timeout-ms", 15000, "client timeout")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *rate <= 0 || *rate > 100000 || *seconds <= 0 || *seconds > 3600 || *rate**seconds > 2000000 || *maxActive < 1 || *size < 64 || *size > 1048576 || *frames < 0 || *frames > 4 || *timeout <= 0 || !isValidBenchID(*prefix) || len(*prefix) > 32 {
		return errors.New("invalid request scenario")
	}
	targetOrigins := parseTargetList(*url, *urlsCSV)
	if len(targetOrigins) == 0 {
		return errors.New("loopback origin required")
	}
	for _, u := range targetOrigins {
		if err := validateLoopbackOrigin(u); err != nil {
			return err
		}
	}
	keys, err := readKeysFile(*path)
	if err != nil {
		return err
	}
	if len(keys) == 0 {
		if *path != "" {
			return errors.New("empty key file")
		}
		keys = []string{""}
	}
	client := http.Client{Transport: &http.Transport{MaxIdleConns: *maxActive * len(targetOrigins), MaxIdleConnsPerHost: *maxActive}, Timeout: time.Duration(*timeout) * time.Millisecond, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	defer client.CloseIdleConnections()
	rows := make([]arrival, *rate**seconds)
	padding := strings.Repeat("bench text ", *size/11+1)
	var wg sync.WaitGroup
	var active atomic.Int64
	start := time.Now()
	for i := range rows {
		a := &rows[i]
		a.ID = fmt.Sprintf("%s-%d", *prefix, i)
		a.Account = i % len(keys)
		a.WorkerIndex = targetWorkerIndex(i, len(targetOrigins), len(keys))
		a.Plan = int64(i) * 1000000 / int64(*rate)
		time.Sleep(time.Until(start.Add(time.Duration(a.Plan) * time.Microsecond)))
		if active.Load() >= int64(*maxActive) {
			a.Result = "dropped"
			continue
		}
		a.Active = int(active.Add(1))
		targetBase := targetOrigins[a.WorkerIndex]
		wg.Add(1)
		go func(a *arrival, originBase string) {
			defer wg.Done()
			defer active.Add(-1)
			a.Dispatch = time.Since(start).Microseconds()
			tag := "[bench_id:" + a.ID + "]"
			body := map[string]any{"model": *model, "stream": *frames > 0, "max_tokens": 8, "messages": []map[string]string{{"role": "user", "content": tag + padding[:*size-len(tag)]}}}
			if *frames > 0 {
				body["stream_options"] = map[string]bool{"include_usage": true}
			}
			raw, _ := json.Marshal(body)
			req, err := http.NewRequest("POST", originBase+"/v1/chat/completions", bytes.NewReader(raw))
			if err != nil {
				a.Result = "invalid_request"
				return
			}
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("User-Agent", a.ID)
			req.Header.Set("X-Request-ID", a.ID)
			if key := keys[a.Account]; key != "" {
				req.Header.Set("Authorization", "Bearer "+key)
			}
			var sent atomic.Int64
			trace := &httptrace.ClientTrace{WroteRequest: func(info httptrace.WroteRequestInfo) {
				if info.Err == nil {
					sent.CompareAndSwap(0, time.Since(start).Microseconds())
				}
			}}
			resp, err := client.Do(req.WithContext(httptrace.WithClientTrace(req.Context(), trace)))
			defer func() {
				a.End = time.Since(start).Microseconds()
				a.Finish = time.Now().UnixMicro()
				a.Sent = sent.Load()
			}()
			if err != nil {
				a.Result = "transport"
				if errors.Is(err, context.DeadlineExceeded) {
					a.Result = "timeout"
				}
				return
			}
			defer resp.Body.Close()
			a.Status = resp.StatusCode
			if a.Status != 200 {
				data, err := io.ReadAll(io.LimitReader(resp.Body, 4096))
				_, _ = io.Copy(io.Discard, resp.Body)
				if err != nil {
					a.Result = "read"
					return
				}
				a.Result = "http"
				reason := strings.ToLower(classifyHTTPError(a.Status, data) + " " + string(data))
				for _, val := range []string{"quota", "concurr", "budget", "database", "timeout", "rate limit", "unavailable", "service is busy"} {
					if strings.Contains(reason, val) {
						if val == "timeout" {
							a.Result = "http_timeout"
						} else {
							a.Result = val
						}
						break
					}
				}
				return
			}
			a.Result = "invalid_body"
			if *frames > 0 {
				expectedNext := 0
				framesSeen := 0
				var sMiss, sDup, sOOO int64
				sawFirst := false
				done, sawUsage, trailingAfterDone, pTok, cTok, err := forEachSSEFrameWithUsage(resp.Body, func(idx int) bool {
					if !sawFirst {
						sawFirst = true
						a.FirstContent = time.Since(start).Microseconds()
					}
					framesSeen++
					switch {
					case idx == expectedNext:
						expectedNext++
					case idx > expectedNext:
						sMiss += int64(idx - expectedNext)
						expectedNext = idx + 1
					case idx == expectedNext-1:
						sDup++
					default:
						sOOO++
					}
					return true
				})
				a.FramesSeen = framesSeen
				a.SawDone = done
				a.SawUsage = sawUsage
				if sawUsage {
					a.UsagePrompt = pTok
					a.UsageCompletion = cTok
				}
				if err != nil {
					a.Result = "read"
					return
				}
				if !done || trailingAfterDone || framesSeen != *frames || expectedNext != *frames || sMiss > 0 || sDup > 0 || sOOO > 0 {
					return
				}
				if *requireUsage && (!sawUsage || pTok != 16 || cTok != *frames) {
					return
				}
			} else {
				data, err := io.ReadAll(resp.Body)
				if err != nil {
					a.Result = "read"
					return
				}
				a.FirstContent = time.Since(start).Microseconds()
				var reply struct {
					Usage *struct {
						Prompt     int `json:"prompt_tokens"`
						Completion int `json:"completion_tokens"`
					} `json:"usage"`
					Choices []struct{ Message struct{ Content string } }
				}
				if json.Unmarshal(data, &reply) != nil {
					return
				}
				if reply.Usage != nil {
					a.SawUsage = true
					a.UsagePrompt = reply.Usage.Prompt
					a.UsageCompletion = reply.Usage.Completion
				}
				if len(reply.Choices) != 1 || reply.Choices[0].Message.Content != "[000000]" {
					return
				}
				if *requireUsage && (reply.Usage == nil || reply.Usage.Prompt != 16 || reply.Usage.Completion != 1) {
					return
				}
			}
			a.Result = "ok"
		}(a, targetBase)
	}
	time.Sleep(time.Until(start.Add(time.Duration(*seconds) * time.Second)))
	windowEnd := time.Now()
	measuredWinDur := windowEnd.Sub(start)
	wg.Wait()
	networkDrainDur := time.Since(windowEnd)
	if *metaFile != "" {
		winUs := measuredWinDur.Microseconds()
		sentInWin, compInWin, lateSent := 0, 0, 0
		perWorkerCounts := make(map[string]int, len(targetOrigins))
		for i := range targetOrigins {
			perWorkerCounts[fmt.Sprintf("w%d", i)] = 0
		}
		for i := range rows {
			if rows[i].Sent > 0 {
				perWorkerCounts[fmt.Sprintf("w%d", rows[i].WorkerIndex)]++
				if rows[i].Sent < winUs {
					sentInWin++
				} else {
					lateSent++
				}
				if rows[i].Result == "ok" && rows[i].End < winUs {
					compInWin++
				}
			}
		}
		meta := requestsMeta{
			WindowStartUnixUs:   start.UnixMicro(),
			WindowEndUnixUs:     windowEnd.UnixMicro(),
			ConfiguredWindowSec: float64(*seconds),
			MeasuredWindowUs:    winUs,
			MeasuredWindowSec:   measuredWinDur.Seconds(),
			NetworkDrainUs:      networkDrainDur.Microseconds(),
			NetworkDrainSec:     networkDrainDur.Seconds(),
			PlannedCount:        len(rows),
			SentInWindow:        sentInWin,
			CompletedInWindow:   compInWin,
			LateSentCount:       lateSent,
			PerWorkerCounts:     perWorkerCounts,
		}
		rawMeta, err := json.Marshal(meta)
		if err != nil {
			return fmt.Errorf("marshal requests meta: %w", err)
		}
		if err := os.WriteFile(*metaFile, rawMeta, 0o600); err != nil {
			return fmt.Errorf("write requests meta: %w", err)
		}
	}
	return json.NewEncoder(os.Stdout).Encode(rows)
}
