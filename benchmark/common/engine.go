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
	maxTimingsStored = 2_000_000 // safety cap; periodic 5s draining keeps active size tiny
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

func parseFrameNumber(content string) (int, bool) {
	start := strings.IndexByte(content, '[')
	if start < 0 || start+8 > len(content) || content[start+7] != ']' {
		return 0, false
	}
	n := 0
	for i := start + 1; i < start+7; i++ {
		if content[i] < '0' || content[i] > '9' {
			return 0, false
		}
		n = n*10 + int(content[i]-'0')
	}
	return n, true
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
}

// forEachSSEFrame parses SSE lines from body, calling onFrame for each numbered content
// frame. Returning false from onFrame stops reading early (used by disconnect checks).
func forEachSSEFrame(body io.Reader, onFrame func(idx int) bool) (sawDone bool, readErr error) {
	reader := bufio.NewReaderSize(body, 8192)
	for {
		line, err := reader.ReadBytes('\n')
		if len(line) > 0 && bytes.HasPrefix(line, []byte("data:")) {
			raw := bytes.TrimSpace(line[5:])
			if bytes.Equal(raw, []byte("[DONE]")) {
				sawDone = true
			} else if bytes.Contains(raw, []byte("[")) {
				var ch sseChunk
				if json.Unmarshal(raw, &ch) == nil && len(ch.Choices) > 0 {
					if idx, ok := parseFrameNumber(ch.Choices[0].Delta.Content); ok && !onFrame(idx) {
						return sawDone, nil
					}
				}
			}
		}
		if err != nil {
			if !errors.Is(err, io.EOF) {
				readErr = err
			}
			return sawDone, readErr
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
}

type mockTimingsResponse struct {
	TimingsUs      map[string]int64 `json:"timings_us"`
	DroppedTimings int64            `json:"dropped_timings"`
}

type mockDrainResponse struct {
	TimingsUs         map[string]int64 `json:"timings_us"`
	DroppedTimings    int64            `json:"dropped_timings"`
	ActiveStreams     int64            `json:"active_streams"`
	TotalRequests     int64            `json:"total_requests"`
	CompletedStreams  int64            `json:"completed_streams"`
	ClientDisconnects int64            `json:"client_disconnects"`
}

type mockServer struct {
	defaultTTFT, defaultInterval                         time.Duration
	defaultFrames                                        int
	expectedModel                                        string
	active, total, completed, disconnects, droppedTiming atomic.Int64
	timingsMu                                            sync.Mutex
	timings                                              map[string]int64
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

func (m *mockServer) swapTimings() (map[string]int64, int64) {
	m.timingsMu.Lock()
	drained := m.timings
	m.timings = make(map[string]int64, 4096)
	m.timingsMu.Unlock()
	return drained, m.droppedTiming.Swap(0)
}

func (m *mockServer) handleCompletions(w http.ResponseWriter, r *http.Request) {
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
	nFrames := m.defaultFrames
	if parsed, err := strconv.Atoi(extractBracketTag(body, []byte("[frames:"))); err == nil && parsed > 0 {
		nFrames = parsed
	}
	interval := m.defaultInterval
	if parsed, err := strconv.ParseFloat(extractBracketTag(body, []byte("[interval_ms:")), 64); err == nil && parsed >= 0 {
		interval = time.Duration(parsed * float64(time.Millisecond))
	}

	m.total.Add(1)
	ctx := r.Context()
	// Reserved synthetic IDs used only by the request correctness suite.
	switch {
	case strings.HasPrefix(benchID, "fault-down") || (strings.HasPrefix(benchID, "fault-fallback") && model == "bench-primary"):
		http.Error(w, "synthetic unavailable", http.StatusServiceUnavailable)
		return
	case strings.HasPrefix(benchID, "fault-client"):
		if !sleepCtx(ctx, 500*time.Millisecond) {
			m.disconnects.Add(1)
			return
		}
	case strings.HasPrefix(benchID, "fault-timeout"):
		if !sleepCtx(ctx, 2500*time.Millisecond) {
			m.disconnects.Add(1)
			return
		}
	case strings.HasPrefix(benchID, "fault-close"):
		if !sleepCtx(ctx, 250*time.Millisecond) {
			m.disconnects.Add(1)
			return
		}
	}
	if !sleepCtx(ctx, m.defaultTTFT) {
		m.disconnects.Add(1)
		return
	}
	if !req.Stream {
		m.recordTiming(benchID, time.Since(tRecv).Microseconds())
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintf(w, `{"id":"chatcmpl-bench","object":"chat.completion","created":0,"model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"[000000]"},"finish_reason":"stop"}],"usage":{"prompt_tokens":16,"completion_tokens":1,"total_tokens":17}}`, model)
		m.completed.Add(1)
		return
	}
	flusher, ok := w.(http.Flusher)
	if !ok {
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
	if !writeFlush() {
		return
	}
	tFirst := time.Now()
	m.recordTiming(benchID, tFirst.Sub(tRecv).Microseconds())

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
					return
				}
			} else if ctx.Err() != nil {
				m.disconnects.Add(1)
				return
			}
		} else if ctx.Err() != nil {
			m.disconnects.Add(1)
			return
		}
		buf.Reset()
		fmt.Fprintf(&buf, `%s{"content":"[%06d]"},"finish_reason":null}]}`+"\n\n", prefix, i)
		if !writeFlush() {
			return
		}
	}

	buf.Reset()
	buf.WriteString(prefix + `{},"finish_reason":"stop"}]}` + "\n\n")
	if req.StreamOptions != nil && req.StreamOptions.IncludeUsage {
		fmt.Fprintf(&buf, `data: {"id":"chatcmpl-bench","object":"chat.completion.chunk","created":0,"model":%s,"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":%d,"total_tokens":%d}}`+"\n\n", string(modelJSON), nFrames, 16+nFrames)
	}
	buf.WriteString("data: [DONE]\n\n")
	if writeFlush() {
		m.completed.Add(1)
	}
}

func runMock(args []string) error {
	fs := flag.NewFlagSet("mock", flag.ContinueOnError)
	addr := fs.String("addr", "127.0.0.1:0", "listen address")
	addrFile := fs.String("addr-file", "", "bound host:port output file")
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
		writeJSON(w, mockStats{m.active.Load(), m.total.Load(), m.completed.Load(), m.disconnects.Load()})
	})
	mux.HandleFunc("/__mock__/timings", func(w http.ResponseWriter, _ *http.Request) {
		t, d := m.swapTimings()
		writeJSON(w, mockTimingsResponse{t, d})
	})
	mux.HandleFunc("/__mock__/drain", func(w http.ResponseWriter, _ *http.Request) {
		t, d := m.swapTimings()
		writeJSON(w, mockDrainResponse{t, d, m.active.Load(), m.total.Swap(0), m.completed.Swap(0), m.disconnects.Swap(0)})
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
	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	go func() {
		<-sigCh
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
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
	mu                          sync.Mutex
	pendingClient               map[string]pendingTTFT
	pendingMock                 map[string]int64
	clientWin, addedWin, warmup latencyHistogram
	droppedMock                 atomic.Int64
}

func (p *ttftPairer) RecordClient(id string, clientUs int64, reqInWin bool) {
	if reqInWin {
		p.clientWin.Record(float64(clientUs) / 1000.0)
	}
	p.mu.Lock()
	if mockUs, ok := p.pendingMock[id]; ok {
		delete(p.pendingMock, id)
		p.mu.Unlock()
		p.recordAdded(clientUs-mockUs, reqInWin)
		return
	}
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
		if rec, ok := p.pendingClient[id]; ok {
			delete(p.pendingClient, id)
			p.recordAdded(rec.clientUs-mockUs, rec.reqInWin)
		} else {
			p.pendingMock[id] = mockUs
		}
	}
	p.mu.Unlock()
}

func (p *ttftPairer) recordAdded(deltaUs int64, reqInWin bool) {
	if reqInWin {
		p.addedWin.Record(float64(deltaUs) / 1000.0)
	} else {
		p.warmup.Record(float64(deltaUs) / 1000.0)
	}
}

type integrityReport struct {
	MissingFrames    int64 `json:"missing_frames"`
	DuplicateFrames  int64 `json:"duplicate_frames"`
	OutOfOrderFrames int64 `json:"out_of_order_frames"`
	TruncatedStreams int64 `json:"truncated_streams"`
	StreamReadErrors int64 `json:"stream_read_errors"`
}

type loadReport struct {
	Concurrency               int               `json:"concurrency"`
	TargetFramesPerSec        float64           `json:"target_frames_per_sec"`
	DurationSec               float64           `json:"duration_sec"`
	RampSec                   float64           `json:"ramp_sec"`
	DrainTimeoutSec           float64           `json:"drain_timeout_sec"`
	ActualDrainSec            float64           `json:"actual_drain_sec"`
	RequestsStarted           int64             `json:"requests_started"`
	StreamsCompleted          int64             `json:"streams_completed"`
	StreamsWithFirstToken     int64             `json:"streams_with_first_token"`
	HTTPErrors                int64             `json:"http_errors"`
	NetErrors                 int64             `json:"net_errors"`
	CorruptOrTruncatedStreams int64             `json:"corrupt_or_truncated_streams"`
	DrainTimedOut             int64             `json:"drain_timed_out"`
	ErrorCount                int64             `json:"error_count"`
	ErrorRate                 float64           `json:"error_rate"`
	WindowRequestsStarted     int64             `json:"window_requests_started"`
	WindowStreamsCompleted    int64             `json:"window_streams_completed"`
	WindowErrorCount          int64             `json:"window_error_count"`
	WindowErrorRate           float64           `json:"window_error_rate"`
	StatusCounts              map[string]int64  `json:"status_counts"`
	ErrorReasons              map[string]int64  `json:"error_reasons"`
	ValidRun                  bool              `json:"valid_run"`
	InvalidReasons            []string          `json:"invalid_reasons"`
	AvgActiveStreams          float64           `json:"avg_active_streams"`
	PeakActiveStreams         int64             `json:"peak_active_streams"`
	AvgWaitingTTFT            float64           `json:"avg_waiting_ttft"`
	PeakWaitingTTFT           int64             `json:"peak_waiting_ttft"`
	WindowFrames              int64             `json:"window_frames"`
	DeliveredFramesPerSec     float64           `json:"delivered_frames_per_sec"`
	ClientTTFTMs              percentileSummary `json:"client_ttft_ms"`
	AddedTTFTMs               percentileSummary `json:"added_ttft_ms"`
	WarmupAddedTTFTMs         percentileSummary `json:"warmup_added_ttft_ms"`
	AddedTTFTInWindowOnly     bool              `json:"added_ttft_in_window_only"`
	ITLMs                     percentileSummary `json:"itl_ms"`
	Integrity                 integrityReport   `json:"integrity"`
	MockDroppedTimings        int64             `json:"mock_dropped_timings"`
	MockAfterDrain            mockStats         `json:"mock_after_drain"`
	WindowTelemetry           json.RawMessage   `json:"window_telemetry,omitempty"`
	PostDrainTelemetry        json.RawMessage   `json:"post_drain_telemetry,omitempty"`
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
	client *http.Client, targetURL, mockURL, model string, keys []string, count, frames int, intervalMs float64,
) error {
	mockBase := strings.TrimRight(mockURL, "/")
	if mockBase != "" {
		if err := doJSON(client, http.MethodPost, mockBase+"/__mock__/drain", &mockDrainResponse{}); err != nil {
			return fmt.Errorf("pre-drain mock: %w", err)
		}
	}
	endpoint := strings.TrimRight(targetURL, "/") + "/v1/chat/completions"
	var wg sync.WaitGroup
	var cancelled atomic.Int64
	var errMu sync.Mutex
	var errs []string
	addErr := func(msg string) { errMu.Lock(); errs = append(errs, msg); errMu.Unlock() }

	for i := 0; i < count; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
			defer cancel()
			var key string
			if len(keys) > 0 {
				key = keys[idx%len(keys)]
			}
			req, err := newStreamRequest(ctx, endpoint, key, model, fmt.Sprintf("disc-%d", idx), frames, intervalMs, "cancel check")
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
				addErr(fmt.Sprintf("status=%d", resp.StatusCode))
				return
			}
			seen := 0
			_, _ = forEachSSEFrame(resp.Body, func(_ int) bool {
				if seen++; seen >= 3 {
					cancelled.Add(1)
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
	return json.NewEncoder(os.Stdout).Encode(map[string]any{
		"requested":               count,
		"cancelled_after_frame_2": int(cancelled.Load()),
		"drain_elapsed_ms":        round3(float64(time.Since(tWait).Microseconds()) / 1000.0),
		"upstream_released":       stats.ActiveStreams == 0 && int(cancelled.Load()) == count && stats.ClientDisconnects >= int64(count),
		"mock_stats":              stats,
		"errors":                  errs,
	})
}

type loadState struct {
	client                     *http.Client
	endpoint, model, padding   string
	runTag                     string
	concurrency, frames        int
	intervalMs                 float64
	tMeasureStart, tMeasureEnd time.Time
	stopNewCtx, drainCtx       context.Context

	started, completed, withFirst, httpErrs, netErrs, corrupt, drainTO, errCnt atomic.Int64
	winStarted, winCompleted, winErrCnt                                        atomic.Int64
	active, waiting, winFrames, miss, dup, ooo, trunc, readErrs                atomic.Int64

	mapMu        sync.Mutex
	statusCounts map[string]int64
	errorReasons map[string]int64
	pairer       *ttftPairer
	itlHist      latencyHistogram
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

func (s *loadState) executeOneStream(workerID, seq int, apiKey string) (stop bool) {
	benchID := fmt.Sprintf("%s-c%d-w%d-s%d", s.runTag, s.concurrency, workerID, seq)
	tReqStart := time.Now()
	reqInWin := !tReqStart.Before(s.tMeasureStart) && tReqStart.Before(s.tMeasureEnd)
	s.started.Add(1)
	if reqInWin {
		s.winStarted.Add(1)
	}

	req, err := newStreamRequest(s.drainCtx, s.endpoint, apiKey, s.model, benchID, s.frames, s.intervalMs, s.padding)
	if err != nil {
		s.recordErr(&s.netErrs, reqInWin, "build_err", "build_err:"+compactString(err.Error(), 120))
		return !sleepCtx(s.stopNewCtx, 25*time.Millisecond)
	}
	s.waiting.Add(1)
	resp, err := s.client.Do(req)
	if err != nil {
		s.waiting.Add(-1)
		if s.drainCtx.Err() != nil {
			s.recordErr(&s.drainTO, reqInWin, "drain_timeout", "drain_timeout:headers")
			return true
		}
		s.recordErr(&s.netErrs, reqInWin, "net_err", "net_err:"+compactString(err.Error(), 120))
		return !sleepCtx(s.stopNewCtx, 25*time.Millisecond)
	}
	if resp.StatusCode != http.StatusOK {
		s.waiting.Add(-1)
		errBuf, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		_, _ = io.Copy(io.Discard, resp.Body)
		_ = resp.Body.Close()
		s.recordErr(&s.httpErrs, reqInWin, strconv.Itoa(resp.StatusCode), classifyHTTPError(resp.StatusCode, errBuf))
		return !sleepCtx(s.stopNewCtx, 25*time.Millisecond)
	}
	s.mapMu.Lock()
	s.statusCounts["200"]++
	s.mapMu.Unlock()

	sawFirst, expectedNext := false, 0
	var sMiss, sDup, sOOO int64
	var prevTime time.Time
	sawDone, readErr := forEachSSEFrame(resp.Body, func(idx int) bool {
		now := time.Now()
		inWin := !now.Before(s.tMeasureStart) && !now.After(s.tMeasureEnd)
		if !sawFirst {
			sawFirst = true
			s.waiting.Add(-1)
			s.active.Add(1)
			s.withFirst.Add(1)
			s.pairer.RecordClient(benchID, now.Sub(tReqStart).Microseconds(), reqInWin)
		} else if inWin {
			s.itlHist.Record(float64(now.Sub(prevTime).Microseconds()) / 1000.0)
		}
		if inWin {
			s.winFrames.Add(1)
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
	_ = resp.Body.Close()
	if sawFirst {
		s.active.Add(-1)
	} else {
		s.waiting.Add(-1)
	}

	switch {
	case s.drainCtx.Err() != nil && (readErr != nil || !sawDone || expectedNext != s.frames):
		s.recordErr(&s.drainTO, reqInWin, "drain_timeout", "drain_timeout:stream")
		return true
	case readErr != nil:
		s.readErrs.Add(1)
		s.recordErr(&s.corrupt, reqInWin, "stream_err", "stream_err:"+compactString(readErr.Error(), 120))
	case !sawDone || expectedNext != s.frames:
		s.trunc.Add(1)
		s.recordErr(&s.corrupt, reqInWin, "", fmt.Sprintf("truncated:saw_done=%t,frames=%d/%d", sawDone, expectedNext, s.frames))
	case sMiss > 0 || sDup > 0 || sOOO > 0:
		s.recordErr(&s.corrupt, reqInWin, "", fmt.Sprintf("corrupt:missing=%d,dup=%d,ooo=%d", sMiss, sDup, sOOO))
	default:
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
	mockURL := fs.String("mock-url", "", "mock provider URL for paired TTFT")
	telemetryURL := fs.String("telemetry-url", "", "optional gateway URL for synchronized telemetry")
	model := fs.String("model", "bench-chat", "model id")
	keysFile := fs.String("keys-file", "", "optional API keys file")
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
	if *targetURL == "" {
		return errors.New("--url is required")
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
		return runDisconnectCheck(client, *targetURL, *mockURL, *model, keys, *disconnectCount, *frames, *intervalMs)
	}

	mockBase, telBase := strings.TrimRight(*mockURL, "/"), strings.TrimRight(*telemetryURL, "/")
	if mockBase != "" {
		if err := doJSON(client, http.MethodPost, mockBase+"/__mock__/drain", &mockDrainResponse{}); err != nil {
			return fmt.Errorf("pre-drain mock: %w", err)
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

	rampDur := time.Duration(*rampSec * float64(time.Second))
	measureDur := time.Duration(*durationSec * float64(time.Second))
	drainDur := time.Duration(effectiveDrain * float64(time.Second))
	var telResetErr, telSnapErr error
	if telBase != "" && rampDur == 0 {
		telResetErr = doJSON(ctrl, http.MethodPost, telBase+"/__bench__/reset", nil)
	}

	tStart := time.Now()
	tMeasureStart, tMeasureEnd := tStart.Add(rampDur), tStart.Add(rampDur+measureDur)
	stopNewCtx, stopNewCancel := context.WithDeadline(context.Background(), tMeasureEnd)
	defer stopNewCancel()
	drainCtx, drainCancel := context.WithDeadline(context.Background(), tMeasureEnd.Add(drainDur))
	defer drainCancel()

	st := &loadState{
		client: client, endpoint: strings.TrimRight(*targetURL, "/") + "/v1/chat/completions",
		model: *model, padding: buildPromptPadding(*promptBytes),
		runTag:      strconv.FormatInt(time.Now().UnixNano()%1_000_000_000, 36),
		concurrency: *concurrency, frames: *frames, intervalMs: *intervalMs,
		tMeasureStart: tMeasureStart, tMeasureEnd: tMeasureEnd,
		stopNewCtx: stopNewCtx, drainCtx: drainCtx,
		statusCounts: make(map[string]int64), errorReasons: make(map[string]int64),
		pairer: &ttftPairer{pendingClient: make(map[string]pendingTTFT, 2048), pendingMock: make(map[string]int64, 2048)},
	}

	var windowTel json.RawMessage
	var bgWG sync.WaitGroup
	if telBase != "" {
		bgWG.Add(1)
		go func() {
			defer bgWG.Done()
			if rampDur > 0 {
				time.Sleep(time.Until(tMeasureStart))
				telResetErr = doJSON(ctrl, http.MethodPost, telBase+"/__bench__/reset", nil)
			}
			time.Sleep(time.Until(tMeasureEnd))
			telSnapErr = doJSON(ctrl, http.MethodGet, telBase+"/__bench__/telemetry", &windowTel)
		}()
	}

	pairStop := make(chan struct{})
	if mockBase != "" {
		bgWG.Add(1)
		go func() {
			defer bgWG.Done()
			ticker := time.NewTicker(5 * time.Second)
			defer ticker.Stop()
			for {
				select {
				case <-ticker.C:
					var tr mockTimingsResponse
					if doJSON(ctrl, http.MethodPost, mockBase+"/__mock__/timings", &tr) == nil {
						st.pairer.MergeMock(tr.TimingsUs, tr.DroppedTimings)
					}
				case <-pairStop:
					return
				}
			}
		}()
	}

	var sumA, sumW, sampleCnt, peakActive, peakWaiting int64
	bgWG.Add(1)
	go func() {
		defer bgWG.Done()
		ticker := time.NewTicker(100 * time.Millisecond)
		defer ticker.Stop()
		for {
			select {
			case now := <-ticker.C:
				if now.Before(tMeasureStart) {
					continue
				}
				if now.After(tMeasureEnd) {
					return
				}
				a, w := st.active.Load(), st.waiting.Load()
				sumA, sumW, sampleCnt = sumA+a, sumW+w, sampleCnt+1
				peakActive, peakWaiting = max(peakActive, a), max(peakWaiting, w)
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
			var key string
			if len(keys) > 0 {
				key = keys[workerID%len(keys)]
			}
			for seq := 1; time.Now().Before(tMeasureEnd); seq++ {
				if st.executeOneStream(workerID, seq, key) {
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
	if telBase != "" {
		_ = doJSON(ctrl, http.MethodGet, telBase+"/__bench__/telemetry", &postDrainTel)
	}
	time.Sleep(150 * time.Millisecond)
	var mockDrain mockDrainResponse
	if mockBase != "" {
		if err := doJSON(client, http.MethodPost, mockBase+"/__mock__/drain", &mockDrain); err != nil {
			return fmt.Errorf("post-drain mock: %w", err)
		}
		st.pairer.MergeMock(mockDrain.TimingsUs, mockDrain.DroppedTimings)
	}

	started, completed, errCnt := st.started.Load(), st.completed.Load(), st.errCnt.Load()
	winStarted, winCompleted, winErrCnt := st.winStarted.Load(), st.winCompleted.Load(), st.winErrCnt.Load()
	drainTO, droppedTimings := st.drainTO.Load(), st.pairer.droppedMock.Load()
	clientTTFT, addedTTFT := st.pairer.clientWin.Summary(), st.pairer.addedWin.Summary()

	invalid := make([]string, 0)
	for _, chk := range []struct {
		bad bool
		msg string
	}{
		{completed == 0, "zero_completed_streams"},
		{winStarted == 0, "zero_window_requests_started"},
		{winCompleted == 0, "zero_window_completed_streams"},
		{clientTTFT.Count == 0, "zero_window_ttft_samples"},
		{mockBase != "" && addedTTFT.Count == 0, "zero_paired_window_ttft_samples"},
		{drainTO > 0, fmt.Sprintf("drain_timed_out=%d", drainTO)},
		{droppedTimings > 0, fmt.Sprintf("mock_dropped_timings=%d", droppedTimings)},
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
	} else if telBase != "" {
		trimmedTel := bytes.TrimSpace(windowTel)
		if len(trimmedTel) == 0 || trimmedTel[0] != '{' {
			invalid = append(invalid, "telemetry_snapshot_invalid")
		}
	}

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
	if *durationSec > 0 {
		deliveredFPS = round3(float64(st.winFrames.Load()) / *durationSec)
	}
	if *intervalMs > 0 {
		targetFPS = round3(float64(*concurrency) * (1000.0 / *intervalMs))
	}

	return json.NewEncoder(os.Stdout).Encode(loadReport{
		Concurrency: *concurrency, TargetFramesPerSec: targetFPS, DurationSec: *durationSec,
		RampSec: *rampSec, DrainTimeoutSec: round3(effectiveDrain), ActualDrainSec: actualDrainSec,
		RequestsStarted: started, StreamsCompleted: completed, StreamsWithFirstToken: st.withFirst.Load(),
		HTTPErrors: st.httpErrs.Load(), NetErrors: st.netErrs.Load(), CorruptOrTruncatedStreams: st.corrupt.Load(),
		DrainTimedOut: drainTO, ErrorCount: errCnt, ErrorRate: ratio(errCnt, started),
		WindowRequestsStarted: winStarted, WindowStreamsCompleted: winCompleted,
		WindowErrorCount: winErrCnt, WindowErrorRate: ratio(winErrCnt, winStarted),
		StatusCounts: st.statusCounts, ErrorReasons: st.errorReasons,
		ValidRun: len(invalid) == 0, InvalidReasons: invalid,
		AvgActiveStreams: avgActive, PeakActiveStreams: peakActive, AvgWaitingTTFT: avgWait, PeakWaitingTTFT: peakWaiting,
		WindowFrames: st.winFrames.Load(), DeliveredFramesPerSec: deliveredFPS,
		ClientTTFTMs: clientTTFT, AddedTTFTMs: addedTTFT, WarmupAddedTTFTMs: st.pairer.warmup.Summary(),
		AddedTTFTInWindowOnly: true, ITLMs: st.itlHist.Summary(),
		Integrity:          integrityReport{st.miss.Load(), st.dup.Load(), st.ooo.Load(), st.trunc.Load(), st.readErrs.Load()},
		MockDroppedTimings: droppedTimings,
		MockAfterDrain:     mockStats{mockDrain.ActiveStreams, mockDrain.TotalRequests, mockDrain.CompletedStreams, mockDrain.ClientDisconnects},
		WindowTelemetry:    windowTel, PostDrainTelemetry: postDrainTel,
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
	Plan, Dispatch, Sent, End int64 // microseconds relative to window start
	Finish                    int64 // Unix microseconds for matching gateway persistence
	Status                    int
	Result                    string
	Active                    int
}

func runRequests(args []string) error {
	fs := flag.NewFlagSet("requests", flag.ContinueOnError)
	url := fs.String("url", "", "loopback HTTP origin")
	model := fs.String("model", "bench-chat", "model")
	path := fs.String("keys", "", "synthetic keys")
	prefix := fs.String("prefix", "bench", "trial ID")
	rate := fs.Int("rate", 100, "scheduled arrivals per second")
	seconds := fs.Int("seconds", 60, "window")
	maxActive := fs.Int("limit", 1024, "drop arrivals at this in-flight bound")
	frames := fs.Int("frames", 0, "numbered content frames, zero selects JSON")
	size := fs.Int("size", 1024, "prompt bytes")
	timeout := fs.Int("timeout-ms", 15000, "client timeout")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *rate <= 0 || *rate > 100000 || *seconds <= 0 || *seconds > 3600 || *rate**seconds > 2000000 || *maxActive < 1 || *size < 64 || *size > 1048576 || *frames < 0 || *frames > 4 || *timeout <= 0 || len(*prefix) > 32 {
		return errors.New("invalid request scenario")
	}
	origin, err := http.NewRequest("GET", *url, nil)
	if err != nil || origin.URL.Scheme != "http" || origin.URL.Hostname() != "127.0.0.1" || origin.URL.Port() == "" || origin.URL.Path != "" || origin.URL.User != nil || origin.URL.RawQuery != "" {
		return errors.New("loopback origin required")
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
	client := http.Client{Transport: &http.Transport{MaxIdleConnsPerHost: *maxActive}, Timeout: time.Duration(*timeout) * time.Millisecond, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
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
		a.Plan = int64(i) * 1000000 / int64(*rate)
		time.Sleep(time.Until(start.Add(time.Duration(a.Plan) * time.Microsecond)))
		if active.Load() >= int64(*maxActive) {
			a.Result = "dropped"
			continue
		}
		a.Active = int(active.Add(1))
		wg.Add(1)
		go func(a *arrival) {
			defer wg.Done()
			defer active.Add(-1)
			a.Dispatch = time.Since(start).Microseconds()
			tag := "[bench_id:" + a.ID + "]"
			body := map[string]any{"model": *model, "stream": *frames > 0, "max_tokens": 8, "messages": []map[string]string{{"role": "user", "content": tag + padding[:*size-len(tag)]}}}
			if *frames > 0 {
				body["stream_options"] = map[string]bool{"include_usage": true}
			}
			raw, _ := json.Marshal(body)
			req, err := http.NewRequest("POST", *url+"/v1/chat/completions", bytes.NewReader(raw))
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
			data, err := io.ReadAll(resp.Body)
			if err != nil {
				a.Result = "read"
				return
			}
			if a.Status != 200 {
				a.Result = "http"
				reason := strings.ToLower(classifyHTTPError(a.Status, data) + " " + string(data))
				for _, val := range []string{"quota", "concurr", "budget", "database", "timeout", "rate limit", "unavailable", "service is busy"} {
					if strings.Contains(reason, val) {
						a.Result = val
						break
					}
				}
				return
			}
			a.Result = "invalid_body"
			if *frames > 0 {
				n := 0
				done, err := forEachSSEFrame(bytes.NewReader(data), func(idx int) bool {
					if idx != n {
						return false
					}
					n++
					return true
				})
				if err != nil || !done || n != *frames {
					return
				}
			} else {
				var reply struct {
					Usage struct {
						Prompt     int `json:"prompt_tokens"`
						Completion int `json:"completion_tokens"`
					} `json:"usage"`
					Choices []struct{ Message struct{ Content string } }
				}
				if json.Unmarshal(data, &reply) != nil || reply.Usage.Prompt != 16 || reply.Usage.Completion != 1 || len(reply.Choices) != 1 || reply.Choices[0].Message.Content != "[000000]" {
					return
				}
			}
			a.Result = "ok"
		}(a)
	}
	time.Sleep(time.Until(start.Add(time.Duration(*seconds) * time.Second)))
	wg.Wait()
	return json.NewEncoder(os.Stdout).Encode(rows)
}
