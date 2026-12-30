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
	"crypto/sha256"
	"encoding/hex"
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
	"sort"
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

type fullPercentileSummary struct {
	Count int     `json:"count"`
	P50   float64 `json:"p50"`
	P95   float64 `json:"p95"`
	P99   float64 `json:"p99"`
	P999  float64 `json:"p999"`
	Max   float64 `json:"max"`
}

func (h *latencyHistogram) SummaryFull() fullPercentileSummary {
	total := h.count.Load()
	if total == 0 {
		return fullPercentileSummary{}
	}
	maxVal := math.Float64frombits(h.maxBits.Load())
	targets := [4]uint64{
		max(1, uint64(math.Ceil(0.50*float64(total)))),
		max(1, uint64(math.Ceil(0.95*float64(total)))),
		max(1, uint64(math.Ceil(0.99*float64(total)))),
		max(1, uint64(math.Ceil(0.999*float64(total)))),
	}
	found := [4]float64{maxVal, maxVal, maxVal, maxVal}
	var acc uint64
	for i, ti := 0, 0; i < histBuckets && ti < 4; i++ {
		if c := h.buckets[i].Load(); c > 0 {
			acc += c
			for ti < 4 && acc >= targets[ti] {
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
	return fullPercentileSummary{int(total), round3(found[0]), round3(found[1]), round3(found[2]), round3(found[3]), round3(maxVal)}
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

const payloadTagPlaceholder = "__BENCH_TAG__"

func normalizeProtocol(raw string) (string, error) {
	p := strings.ToLower(strings.TrimSpace(raw))
	if p == "" || p == "chat" {
		return "chat", nil
	}
	if p == "messages" {
		return "messages", nil
	}
	if p == "responses" {
		return "", errors.New("protocol \"responses\" is deferred; supported protocols are chat and messages")
	}
	return "", fmt.Errorf("unsupported protocol %q (expected chat or messages)", raw)
}

func endpointPathForProtocol(proto string) string {
	if proto == "messages" {
		return "/v1/messages"
	}
	return "/v1/chat/completions"
}

func expectedStopReason(proto string) string {
	if proto == "messages" {
		return "end_turn"
	}
	return "stop"
}

func loadPayloadTemplate(path string) ([]byte, error) {
	if strings.TrimSpace(path) == "" {
		return nil, nil
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if !bytes.Contains(raw, []byte(payloadTagPlaceholder)) {
		return nil, fmt.Errorf("payload template %s missing %s placeholder", path, payloadTagPlaceholder)
	}
	return raw, nil
}

func applyProtocolHeaders(req *http.Request, protocol, apiKey, benchID string) {
	req.Header.Set("Content-Type", "application/json")
	if benchID != "" {
		req.Header.Set("X-Request-ID", benchID)
		req.Header.Set("User-Agent", benchID)
	}
	if protocol == "messages" {
		req.Header.Set("anthropic-version", "2023-06-01")
		if apiKey != "" {
			req.Header.Set("x-api-key", apiKey)
		}
		return
	}
	if apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+apiKey)
	}
}

func marshalProtocolBody(protocol, model, content string, stream bool, maxTokens int) []byte {
	if protocol == "messages" {
		if maxTokens < 16 {
			maxTokens = 64
		}
		body, _ := json.Marshal(map[string]any{
			"model":      model,
			"max_tokens": maxTokens,
			"stream":     stream,
			"messages":   []map[string]string{{"role": "user", "content": content}},
		})
		return body
	}
	payload := map[string]any{
		"model":    model,
		"stream":   stream,
		"messages": []map[string]string{{"role": "user", "content": content}},
	}
	if maxTokens > 0 {
		payload["max_tokens"] = maxTokens
	}
	if stream {
		payload["stream_options"] = map[string]any{"include_usage": true}
	}
	body, _ := json.Marshal(payload)
	return body
}

func newProtocolStreamRequest(
	ctx context.Context,
	endpoint, protocol, apiKey, model, benchID string,
	frames int,
	intervalMs float64,
	padding string,
	payloadTemplate []byte,
) (*http.Request, int64, error) {
	tag := fmt.Sprintf("[bench_id:%s][frames:%d][interval_ms:%.3f]", benchID, frames, intervalMs)
	var body []byte
	if len(payloadTemplate) > 0 {
		body = bytes.Replace(payloadTemplate, []byte(payloadTagPlaceholder), []byte(tag), 1)
	} else {
		maxTok := max(64, frames*4)
		body = marshalProtocolBody(protocol, model, tag+" "+padding, true, maxTok)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(body))
	if err != nil {
		return nil, 0, err
	}
	applyProtocolHeaders(req, protocol, apiKey, benchID)
	return req, int64(len(body)), nil
}

func newStreamRequest(
	ctx context.Context, endpoint, apiKey, model, benchID string, frames int, intervalMs float64, padding string,
) (*http.Request, error) {
	req, _, err := newProtocolStreamRequest(ctx, endpoint, "chat", apiKey, model, benchID, frames, intervalMs, padding, nil)
	return req, err
}

type sseChunk struct {
	Choices []struct {
		Delta struct {
			Content string `json:"content"`
		} `json:"delta"`
		FinishReason string `json:"finish_reason"`
	} `json:"choices"`
	Usage *struct {
		PromptTokens     int `json:"prompt_tokens"`
		CompletionTokens int `json:"completion_tokens"`
	} `json:"usage"`
	Error json.RawMessage `json:"error"`
}

type sseStreamOutcome struct {
	SawDone             bool
	SawUsage            bool
	TrailingAfterDone   bool
	PromptTokens        int
	CompletionTokens    int
	WireEvents          int64
	WireBytes           int64
	BlockProtocolErrors int64
	StopReason          string
	ReadErr             error
}

// forEachSSEFrame parses SSE lines from body, calling onFrame for each numbered content
// frame. Returning false from onFrame stops reading early (used by disconnect checks).
func forEachSSEFrame(body io.Reader, onFrame func(idx int) bool) (sawDone bool, readErr error) {
	out := consumeProtocolSSE(body, "chat", 0, onFrame)
	return out.SawDone, out.ReadErr
}

func forEachSSEFrameWithUsage(
	body io.Reader, onFrame func(idx int) bool,
) (sawDone, sawUsage, trailingAfterDone bool, promptTokens, completionTokens int, readErr error) {
	out := consumeProtocolSSE(body, "chat", 0, onFrame)
	return out.SawDone, out.SawUsage, out.TrailingAfterDone, out.PromptTokens, out.CompletionTokens, out.ReadErr
}

func isValidSourceTag(tag string) bool {
	if len(tag) == 0 || len(tag) > 64 {
		return false
	}
	for i := 0; i < len(tag); i++ {
		c := tag[i]
		ok := (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
			c == '-' || c == '_' || c == '.' || c == ':'
		if !ok {
			return false
		}
	}
	return true
}

func parseFrameIndex(s string) (int, bool) {
	if len(s) != 8 || s[0] != '[' || s[7] != ']' {
		return 0, false
	}
	n := 0
	for i := 1; i < 7; i++ {
		if s[i] < '0' || s[i] > '9' {
			return 0, false
		}
		n = n*10 + int(s[i]-'0')
	}
	return n, true
}

func isPartialFrameIndexPrefix(s string) bool {
	if len(s) == 0 || len(s) >= 8 || s[0] != '[' {
		return false
	}
	for i := 1; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return true
}

// parseSingleFrameContent parses either plain "[000000]" or source-tagged "{src:<tag>}[000000]".
func parseSingleFrameContent(content string) (idx int, src string, ok bool) {
	if strings.HasPrefix(content, "{src:") {
		closeIdx := strings.IndexByte(content, '}')
		if closeIdx <= 5 {
			return 0, "", false
		}
		tag := content[5:closeIdx]
		if !isValidSourceTag(tag) {
			return 0, "", false
		}
		n, valid := parseFrameIndex(content[closeIdx+1:])
		if !valid {
			return 0, "", false
		}
		return n, tag, true
	}
	n, valid := parseFrameIndex(content)
	if !valid {
		return 0, "", false
	}
	return n, "", true
}

func consumeNumberedMarkers(pending string, allowSourceTag bool, onFrame func(idx int, src string) bool) (string, bool) {
	for len(pending) > 0 {
		start := strings.IndexByte(pending, '[')
		if allowSourceTag {
			if brace := strings.IndexByte(pending, '{'); brace >= 0 && (start < 0 || brace < start) {
				start = brace
			}
		}
		if start < 0 {
			return "", true
		}
		if start > 0 {
			pending = pending[start:]
		}
		if pending[0] == '{' {
			if len(pending) < 5 {
				if strings.HasPrefix("{src:", pending) {
					return pending, true
				}
				pending = pending[1:]
				continue
			}
			if !strings.HasPrefix(pending, "{src:") {
				pending = pending[1:]
				continue
			}
			closeIdx := strings.IndexByte(pending, '}')
			if closeIdx < 0 {
				// Wait for more chunk bytes if plausible tag is still arriving.
				if len(pending) <= 70 {
					return pending, true
				}
				pending = pending[1:]
				continue
			}
			tag := pending[5:closeIdx]
			if !isValidSourceTag(tag) {
				pending = pending[1:]
				continue
			}
			rest := pending[closeIdx+1:]
			if len(rest) == 0 || isPartialFrameIndexPrefix(rest) {
				return pending, true
			}
			if len(rest) >= 8 {
				if n, valid := parseFrameIndex(rest[:8]); valid {
					pending = rest[8:]
					if !onFrame(n, tag) {
						return pending, false
					}
					continue
				}
			}
			pending = pending[1:]
			continue
		}
		// Plain "[000000]" marker without source tag.
		if isPartialFrameIndexPrefix(pending) {
			return pending, true
		}
		if len(pending) >= 8 {
			if n, valid := parseFrameIndex(pending[:8]); valid {
				pending = pending[8:]
				if !onFrame(n, "") {
					return pending, false
				}
				continue
			}
		}
		pending = pending[1:]
	}
	return "", true
}

func consumeProtocolSSE(
	body io.Reader, protocol string, slowReadMs float64, onFrame func(idx int) bool,
) sseStreamOutcome {
	return readProtocolSSE(body, protocol, slowReadMs, false, func(idx int, _ string) bool { return onFrame(idx) })
}

func readProtocolSSE(
	body io.Reader, protocol string, slowReadMs float64, allowSourceTag bool, onFrame func(idx int, src string) bool,
) sseStreamOutcome {
	if protocol == "messages" {
		return consumeMessagesSSE(body, slowReadMs, allowSourceTag, onFrame)
	}
	return consumeChatSSE(body, slowReadMs, allowSourceTag, onFrame)
}

func consumeChatSSE(
	body io.Reader, slowReadMs float64, allowSourceTag bool, onFrame func(idx int, src string) bool,
) sseStreamOutcome {
	var out sseStreamOutcome
	reader := bufio.NewReaderSize(body, 8192)
	pending := ""
	sawFinishReason := false
	slowDur := time.Duration(slowReadMs * float64(time.Millisecond))
	for {
		line, err := reader.ReadBytes('\n')
		out.WireBytes += int64(len(line))
		if len(line) > 0 && bytes.HasPrefix(line, []byte("data:")) {
			raw := bytes.TrimSpace(line[5:])
			if len(raw) > 0 {
				out.WireEvents++
				if slowDur > 0 {
					time.Sleep(slowDur)
				}
			}
			if out.SawDone {
				if len(raw) > 0 {
					out.TrailingAfterDone = true
				}
			} else if bytes.Equal(raw, []byte("[DONE]")) {
				out.SawDone = true
			} else if len(raw) > 0 {
				var ch sseChunk
				if json.Unmarshal(raw, &ch) != nil {
					out.BlockProtocolErrors++
				} else {
					errTrim := bytes.TrimSpace(ch.Error)
					if len(errTrim) > 0 && !bytes.Equal(errTrim, []byte("null")) {
						out.BlockProtocolErrors++
					}
					if ch.Usage != nil {
						out.SawUsage = true
						out.PromptTokens = ch.Usage.PromptTokens
						out.CompletionTokens = ch.Usage.CompletionTokens
					}
					if len(ch.Choices) > 0 {
						if ch.Choices[0].Delta.Content != "" {
							if sawFinishReason {
								out.BlockProtocolErrors++
							}
							var cont bool
							pending, cont = consumeNumberedMarkers(pending+ch.Choices[0].Delta.Content, allowSourceTag, onFrame)
							if !cont {
								return out
							}
						}
						if ch.Choices[0].FinishReason != "" {
							if sawFinishReason {
								out.BlockProtocolErrors++
							} else {
								sawFinishReason = true
								out.StopReason = ch.Choices[0].FinishReason
							}
						}
					}
				}
			}
		}
		if err != nil {
			if !errors.Is(err, io.EOF) {
				out.ReadErr = err
			}
			if pending != "" {
				out.BlockProtocolErrors++
			}
			return out
		}
	}
}

func consumeMessagesSSE(body io.Reader, slowReadMs float64, allowSourceTag bool, onFrame func(idx int, src string) bool) sseStreamOutcome {
	var out sseStreamOutcome
	reader := bufio.NewReaderSize(body, 8192)
	pending := ""
	slowDur := time.Duration(slowReadMs * float64(time.Millisecond))
	sawMsgStart := false
	sawMsgDelta := false
	openBlockIdx := -1
	openBlockType := ""
	expectedNextBlockIdx := 0
	startInputSeed := 0
	hasTerminalInput := false

	processEvent := func(raw []byte) bool {
		if len(raw) == 0 {
			return true
		}
		out.WireEvents++
		if slowDur > 0 {
			time.Sleep(slowDur)
		}
		if out.SawDone {
			out.TrailingAfterDone = true
			return true
		}
		var ev struct {
			Type         string `json:"type"`
			Index        *int   `json:"index"`
			ContentBlock *struct {
				Type string `json:"type"`
			} `json:"content_block"`
			Delta *struct {
				Type       string `json:"type"`
				Text       string `json:"text"`
				StopReason string `json:"stop_reason"`
			} `json:"delta"`
			Message *struct {
				Usage *struct {
					InputTokens int `json:"input_tokens"`
				} `json:"usage"`
			} `json:"message"`
			Usage *struct {
				InputTokens  *int `json:"input_tokens"`
				OutputTokens *int `json:"output_tokens"`
			} `json:"usage"`
		}
		if json.Unmarshal(raw, &ev) != nil {
			out.BlockProtocolErrors++
			return true
		}
		switch ev.Type {
		case "ping":
			return true
		case "error":
			out.BlockProtocolErrors++
			return true
		case "message_start":
			if sawMsgStart {
				out.BlockProtocolErrors++
			}
			sawMsgStart = true
			if ev.Message != nil && ev.Message.Usage != nil {
				startInputSeed = ev.Message.Usage.InputTokens
			}
		case "content_block_start":
			if !sawMsgStart || sawMsgDelta || openBlockIdx >= 0 || ev.Index == nil || *ev.Index != expectedNextBlockIdx || ev.ContentBlock == nil || ev.ContentBlock.Type == "" {
				out.BlockProtocolErrors++
			}
			if ev.Index != nil {
				openBlockIdx = *ev.Index
				expectedNextBlockIdx = *ev.Index + 1
				if ev.ContentBlock != nil {
					openBlockType = ev.ContentBlock.Type
				} else {
					openBlockType = ""
				}
			}
		case "content_block_delta":
			if !sawMsgStart || sawMsgDelta || openBlockIdx < 0 || ev.Index == nil || *ev.Index != openBlockIdx || ev.Delta == nil || ev.Delta.Type == "" {
				out.BlockProtocolErrors++
			} else {
				switch ev.Delta.Type {
				case "text_delta":
					if openBlockType != "text" {
						out.BlockProtocolErrors++
					}
				case "thinking_delta", "signature_delta":
					if openBlockType != "thinking" {
						out.BlockProtocolErrors++
					}
				case "input_json_delta":
					if openBlockType != "tool_use" {
						out.BlockProtocolErrors++
					}
				default:
					out.BlockProtocolErrors++
				}
			}
			if ev.Delta != nil && ev.Delta.Type == "text_delta" && ev.Delta.Text != "" {
				var cont bool
				pending, cont = consumeNumberedMarkers(pending+ev.Delta.Text, allowSourceTag, onFrame)
				if !cont {
					return false
				}
			}
		case "content_block_stop":
			if !sawMsgStart || sawMsgDelta || openBlockIdx < 0 || ev.Index == nil || *ev.Index != openBlockIdx {
				out.BlockProtocolErrors++
			} else {
				openBlockIdx = -1
				openBlockType = ""
			}
		case "message_delta":
			if !sawMsgStart || sawMsgDelta || openBlockIdx >= 0 {
				out.BlockProtocolErrors++
			}
			sawMsgDelta = true
			if ev.Delta != nil && ev.Delta.StopReason != "" {
				out.StopReason = ev.Delta.StopReason
			}
			if ev.Usage != nil {
				out.SawUsage = true
				if ev.Usage.InputTokens != nil {
					out.PromptTokens = *ev.Usage.InputTokens
					hasTerminalInput = true
				}
				if ev.Usage.OutputTokens != nil {
					out.CompletionTokens = *ev.Usage.OutputTokens
				}
			}
		case "message_stop":
			if !sawMsgStart || openBlockIdx >= 0 || !sawMsgDelta {
				out.BlockProtocolErrors++
			}
			out.SawDone = true
		}
		return true
	}

	for {
		line, err := reader.ReadBytes('\n')
		out.WireBytes += int64(len(line))
		if len(line) > 0 && bytes.HasPrefix(line, []byte("data:")) {
			raw := bytes.TrimSpace(line[5:])
			if !processEvent(raw) {
				return out
			}
		}
		if err != nil {
			if !errors.Is(err, io.EOF) {
				out.ReadErr = err
			}
			if !hasTerminalInput && startInputSeed > 0 {
				out.PromptTokens = startInputSeed
			}
			if !sawMsgStart || !sawMsgDelta || openBlockIdx >= 0 || pending != "" {
				if out.SawDone {
					out.BlockProtocolErrors++
				}
			}
			return out
		}
	}
}

func parseNonStreamProtocolResponse(
	data []byte, protocol string, requireUsage bool, expectedPromptTokens int, allowSourceTag bool,
) (ok, sawUsage bool, promptTok, compTok int, winnerSource string) {
	var content string
	if protocol == "messages" {
		var reply struct {
			Type       string `json:"type"`
			Role       string `json:"role"`
			StopReason string `json:"stop_reason"`
			Content    []struct {
				Type string `json:"type"`
				Text string `json:"text"`
			} `json:"content"`
			Usage *struct {
				InputTokens  int `json:"input_tokens"`
				OutputTokens int `json:"output_tokens"`
			} `json:"usage"`
		}
		if json.Unmarshal(data, &reply) != nil {
			return false, false, 0, 0, ""
		}
		if reply.Usage != nil {
			sawUsage = true
			promptTok = reply.Usage.InputTokens
			compTok = reply.Usage.OutputTokens
		}
		var text strings.Builder
		for _, b := range reply.Content {
			if b.Type == "text" {
				text.WriteString(b.Text)
			}
		}
		if reply.Type != "message" || reply.Role != "assistant" || reply.StopReason != "end_turn" {
			return false, sawUsage, promptTok, compTok, ""
		}
		content = text.String()
	} else {
		var reply struct {
			Usage *struct {
				Prompt     int `json:"prompt_tokens"`
				Completion int `json:"completion_tokens"`
			} `json:"usage"`
			Choices []struct {
				Message struct {
					Content string `json:"content"`
				} `json:"message"`
				FinishReason string `json:"finish_reason"`
			} `json:"choices"`
		}
		if json.Unmarshal(data, &reply) != nil {
			return false, false, 0, 0, ""
		}
		if reply.Usage != nil {
			sawUsage = true
			promptTok = reply.Usage.Prompt
			compTok = reply.Usage.Completion
		}
		if len(reply.Choices) != 1 || reply.Choices[0].FinishReason != "stop" {
			return false, sawUsage, promptTok, compTok, ""
		}
		content = reply.Choices[0].Message.Content
	}
	idx, src, valid := parseSingleFrameContent(content)
	if !valid || idx != 0 || (!allowSourceTag && src != "") {
		return false, sawUsage, promptTok, compTok, ""
	}
	winnerSource = src
	if requireUsage && (!sawUsage || (expectedPromptTokens > 0 && promptTok != expectedPromptTokens) || compTok != 1) {
		return false, sawUsage, promptTok, compTok, winnerSource
	}
	return true, sawUsage, promptTok, compTok, winnerSource
}

// ---------------------------------------------------------------------------
// Subcommand: mock
// ---------------------------------------------------------------------------

type mockReqBody struct {
	Model         string            `json:"model"`
	Stream        bool              `json:"stream"`
	Rid           string            `json:"rid"`
	Tools         []json.RawMessage `json:"tools"`
	ToolChoice    json.RawMessage   `json:"tool_choice"`
	StreamOptions *struct {
		IncludeUsage bool `json:"include_usage"`
	} `json:"stream_options"`
}

type mockEndpointSpec struct {
	Alias                  string   `json:"alias"`
	Addr                   string   `json:"addr"`
	FrameSourceTag         string   `json:"frame_source_tag,omitempty"`
	TTFTMs                 *float64 `json:"ttft_ms,omitempty"`
	LongTTFTMs             *float64 `json:"long_ttft_ms,omitempty"`
	ShortTTFTMs            *float64 `json:"short_ttft_ms,omitempty"`
	FailStatus             int      `json:"fail_status,omitempty"`
	FailEvery              int      `json:"fail_every,omitempty"`
	NimbusLocal            bool     `json:"nimbus_local,omitempty"`
	ShortStreamSingleFrame bool     `json:"short_stream_single_frame,omitempty"`
}

type mockEndpointRuntime struct {
	spec              mockEndpointSpec
	total             atomic.Int64
	business          atomic.Int64
	probes            atomic.Int64
	completed         atomic.Int64
	errors            atomic.Int64
	cancelled         atomic.Int64
	inFlight          atomic.Int64
	activeStreams     atomic.Int64
	ridPresent        atomic.Int64
	toolChoicePresent atomic.Int64
}

type mockEndpointStats struct {
	TotalRequests     int64 `json:"total_requests"`
	BusinessRequests  int64 `json:"business_requests"`
	ProbeRequests     int64 `json:"probe_requests"`
	Completed         int64 `json:"completed"`
	Errors            int64 `json:"errors"`
	Cancelled         int64 `json:"cancelled"`
	InFlight          int64 `json:"in_flight"`
	ActiveStreams     int64 `json:"active_streams"`
	RidPresent        int64 `json:"rid_present"`
	ToolChoicePresent int64 `json:"tool_choice_present"`
}

type mockStats struct {
	ActiveStreams     int64                        `json:"active_streams"`
	TotalRequests     int64                        `json:"total_requests"`
	BusinessRequests  int64                        `json:"business_requests,omitempty"`
	ProbeRequests     int64                        `json:"probe_requests,omitempty"`
	CompletedStreams  int64                        `json:"completed_streams"`
	ClientDisconnects int64                        `json:"client_disconnects"`
	InFlight          int64                        `json:"in_flight"`
	PeakInFlight      int64                        `json:"peak_in_flight"`
	PerEndpoint       map[string]mockEndpointStats `json:"per_endpoint,omitempty"`
}

type mockToolSummary struct {
	Type         string `json:"type"`
	Name         string `json:"name"`
	SchemaSHA256 string `json:"schema_sha256"`
	Valid        bool   `json:"valid"`
}

func summarizeMockTools(rawTools []json.RawMessage) []mockToolSummary {
	if len(rawTools) == 0 {
		return nil
	}
	out := make([]mockToolSummary, 0, len(rawTools))
	for _, raw := range rawTools {
		var t struct {
			Type     string `json:"type"`
			Function *struct {
				Name        string         `json:"name"`
				Description string         `json:"description"`
				Parameters  map[string]any `json:"parameters"`
			} `json:"function"`
		}
		summary := mockToolSummary{}
		if json.Unmarshal(raw, &t) == nil {
			summary.Type = t.Type
			if t.Function != nil {
				summary.Name = t.Function.Name
				if t.Function.Parameters != nil {
					var buf bytes.Buffer
					enc := json.NewEncoder(&buf)
					enc.SetEscapeHTML(false)
					if enc.Encode(t.Function.Parameters) == nil {
						canon := bytes.TrimSuffix(buf.Bytes(), []byte("\n"))
						sum := sha256.Sum256(canon)
						summary.SchemaSHA256 = hex.EncodeToString(sum[:])
					}
					typeStr, _ := t.Function.Parameters["type"].(string)
					props, hasProps := t.Function.Parameters["properties"].(map[string]any)
					if t.Type == "function" && strings.TrimSpace(t.Function.Name) != "" && typeStr == "object" && hasProps && len(props) > 0 && summary.SchemaSHA256 != "" {
						summary.Valid = true
					}
				}
			}
		}
		out = append(out, summary)
	}
	return out
}

type mockAttemptEvent struct {
	Seq               int64             `json:"seq"`
	BenchID           string            `json:"bench_id"`
	EndpointAlias     string            `json:"endpoint_alias"`
	AttemptSeq        int               `json:"attempt_seq"`
	Model             string            `json:"model"`
	Stream            bool              `json:"stream"`
	IsProbe           bool              `json:"is_probe,omitempty"`
	RidPresent        bool              `json:"rid_present,omitempty"`
	Rid               string            `json:"rid,omitempty"`
	ToolChoicePresent bool              `json:"tool_choice_present,omitempty"`
	RequestPath       string            `json:"request_path,omitempty"`
	RequestBytes      int               `json:"request_bytes,omitempty"`
	ToolsCount        int               `json:"tools_count,omitempty"`
	Tools             []mockToolSummary `json:"tools,omitempty"`
	ResponsePlan      string            `json:"response_plan,omitempty"`
	TargetTTFTMs      float64           `json:"target_ttft_ms,omitempty"`
	ReceivedUnixUs    int64             `json:"received_unix_us"`
	FirstContentUs    int64             `json:"first_content_us"`
	EndUs             int64             `json:"end_us"`
	Status            int               `json:"status"`
	Outcome           string            `json:"outcome"`
	FramesSent        int               `json:"frames_sent"`
	ContentFlushes    int               `json:"content_flushes,omitempty"`
	PromptTokens      int               `json:"prompt_tokens"`
	CompletionTokens  int               `json:"completion_tokens"`
	UsageReported     bool              `json:"usage_reported"`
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
	defaultFrames, framesPerFlush                                       int
	expectedModel                                                       string
	active, total, completed, disconnects, droppedTiming, droppedEvents atomic.Int64
	businessTotal, probeTotal                                           atomic.Int64
	inFlight, peakInFlight                                              atomic.Int64
	timingsMu                                                           sync.Mutex
	timings                                                             map[string]int64
	eventsMu                                                            sync.Mutex
	attemptCounts                                                       map[string]int
	events                                                              []mockAttemptEvent
	nextEventSeq                                                        int64
	barriersMu                                                          sync.Mutex
	barriers                                                            map[string]*mockBarrier
	endpointsMu                                                         sync.Mutex
	endpoints                                                           map[string]*mockEndpointRuntime
	endpointURLs                                                        map[string]string
}

func (m *mockServer) getOrCreateEndpoint(alias string) *mockEndpointRuntime {
	m.endpointsMu.Lock()
	defer m.endpointsMu.Unlock()
	if m.endpoints == nil {
		m.endpoints = make(map[string]*mockEndpointRuntime)
	}
	ep, ok := m.endpoints[alias]
	if !ok {
		ep = &mockEndpointRuntime{spec: mockEndpointSpec{Alias: alias}}
		m.endpoints[alias] = ep
	}
	return ep
}

func (m *mockServer) snapshotPerEndpoint() map[string]mockEndpointStats {
	m.endpointsMu.Lock()
	defer m.endpointsMu.Unlock()
	if len(m.endpoints) == 0 {
		return nil
	}
	out := make(map[string]mockEndpointStats, len(m.endpoints))
	for alias, ep := range m.endpoints {
		out[alias] = mockEndpointStats{
			TotalRequests:     ep.total.Load(),
			BusinessRequests:  ep.business.Load(),
			ProbeRequests:     ep.probes.Load(),
			Completed:         ep.completed.Load(),
			Errors:            ep.errors.Load(),
			Cancelled:         ep.cancelled.Load(),
			InFlight:          ep.inFlight.Load(),
			ActiveStreams:     ep.activeStreams.Load(),
			RidPresent:        ep.ridPresent.Load(),
			ToolChoicePresent: ep.toolChoicePresent.Load(),
		}
	}
	return out
}

func hasForcedToolChoice(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || bytes.Equal(trimmed, []byte("null")) {
		return false
	}
	if bytes.Equal(trimmed, []byte(`"auto"`)) || bytes.Equal(trimmed, []byte(`"none"`)) {
		return false
	}
	return true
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
	if ev.BenchID == "" && !ev.IsProbe {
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
	m.businessTotal.Store(0)
	m.probeTotal.Store(0)
	m.completed.Store(0)
	m.disconnects.Store(0)
	m.peakInFlight.Store(m.inFlight.Load())
	m.endpointsMu.Lock()
	for _, ep := range m.endpoints {
		ep.total.Store(0)
		ep.business.Store(0)
		ep.probes.Store(0)
		ep.completed.Store(0)
		ep.errors.Store(0)
		ep.cancelled.Store(0)
		ep.ridPresent.Store(0)
		ep.toolChoicePresent.Store(0)
	}
	m.endpointsMu.Unlock()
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
	m.handleCompletionsWithEndpoint(w, r, "", nil)
}

func (m *mockServer) handleCompletionsWithAlias(w http.ResponseWriter, r *http.Request, defaultAlias string) {
	m.handleCompletionsWithEndpoint(w, r, defaultAlias, nil)
}

func (m *mockServer) handleCompletionsWithEndpoint(w http.ResponseWriter, r *http.Request, defaultAlias string, epRT *mockEndpointRuntime) {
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
	isProbe := benchID == "" && (bytes.Contains(body, []byte("Write a one-sentence greeting.")) || strings.TrimSpace(r.Header.Get("X-Probe")) != "")
	ridPresent := strings.TrimSpace(req.Rid) != ""
	toolChoicePresent := hasForcedToolChoice(req.ToolChoice)
	endpointAlias := defaultAlias
	if endpointAlias == "" && epRT != nil && epRT.spec.Alias != "" {
		endpointAlias = epRT.spec.Alias
	}
	if endpointAlias == "" {
		endpointAlias = "primary"
		if strings.HasPrefix(r.URL.Path, "/secondary/") {
			endpointAlias = "secondary"
		}
	}
	if epRT == nil {
		epRT = m.getOrCreateEndpoint(endpointAlias)
	}
	planTag := extractBracketTag(body, []byte("[plan:"))
	if planTag != "" && (!isValidBenchID(planTag) || len(planTag) > 32) {
		planTag = ""
	}
	framesExplicit := false
	nFrames := m.defaultFrames
	if parsed, err := strconv.Atoi(extractBracketTag(body, []byte("[frames:"))); err == nil && parsed > 0 {
		nFrames = parsed
		framesExplicit = true
	}
	interval := m.defaultInterval
	if parsed, err := strconv.ParseFloat(extractBracketTag(body, []byte("[interval_ms:")), 64); err == nil && parsed >= 0 {
		interval = time.Duration(parsed * float64(time.Millisecond))
	}
	if isProbe {
		nFrames = 1
		interval = 0
	} else if planTag == "short" && !framesExplicit && req.Stream && (ridPresent || epRT.spec.NimbusLocal || epRT.spec.ShortStreamSingleFrame) {
		// Nimbus admission promotes non-streaming client chat requests to buffered upstream streams
		// across the model's routes (both local SGLang with rid and cloud offload targets).
		nFrames = 1
		interval = 0
	}
	ttft := m.defaultTTFT
	hasPlanOverride := false
	if parsed, err := strconv.ParseFloat(extractBracketTag(body, []byte("[ttft_ms:")), 64); err == nil && parsed >= 0 && parsed <= 60000 {
		ttft = time.Duration(parsed * float64(time.Millisecond))
		hasPlanOverride = true
	}
	if planTag != "" {
		hasPlanOverride = true
	}
	if planTag == "long" && epRT.spec.LongTTFTMs != nil && *epRT.spec.LongTTFTMs >= 0 {
		ttft = time.Duration(*epRT.spec.LongTTFTMs * float64(time.Millisecond))
		hasPlanOverride = true
	} else if planTag == "short" && epRT.spec.ShortTTFTMs != nil && *epRT.spec.ShortTTFTMs >= 0 {
		ttft = time.Duration(*epRT.spec.ShortTTFTMs * float64(time.Millisecond))
		hasPlanOverride = true
	} else if epRT.spec.TTFTMs != nil && *epRT.spec.TTFTMs >= 0 {
		ttft = time.Duration(*epRT.spec.TTFTMs * float64(time.Millisecond))
		hasPlanOverride = true
	}
	stallFrame := -1
	var stallDur time.Duration
	if stallSpec := extractBracketTag(body, []byte("[stall_after_frame:")); stallSpec != "" {
		parts := strings.Split(stallSpec, ":")
		if len(parts) == 2 {
			fIdx, err1 := strconv.Atoi(parts[0])
			ms, err2 := strconv.Atoi(parts[1])
			if err1 == nil && err2 == nil && fIdx >= 0 && ms > 0 && ms <= 15000 {
				stallFrame = fIdx
				stallDur = time.Duration(ms) * time.Millisecond
			}
		}
	}

	m.total.Add(1)
	epRT.total.Add(1)
	var epBizSeq int64
	if isProbe {
		m.probeTotal.Add(1)
		epRT.probes.Add(1)
	} else {
		m.businessTotal.Add(1)
		epBizSeq = epRT.business.Add(1)
	}
	if ridPresent {
		epRT.ridPresent.Add(1)
	}
	if toolChoicePresent {
		epRT.toolChoicePresent.Add(1)
	}
	m.enterInFlight()
	epRT.inFlight.Add(1)
	defer func() {
		epRT.inFlight.Add(-1)
		m.inFlight.Add(-1)
	}()
	attemptSeq := m.nextAttempt(benchID)
	ev := mockAttemptEvent{
		BenchID:           benchID,
		EndpointAlias:     endpointAlias,
		AttemptSeq:        attemptSeq,
		Model:             model,
		Stream:            req.Stream,
		IsProbe:           isProbe,
		RidPresent:        ridPresent,
		Rid:               strings.TrimSpace(req.Rid),
		ToolChoicePresent: toolChoicePresent,
		RequestPath:       r.URL.Path,
		RequestBytes:      len(body),
		ToolsCount:        len(req.Tools),
		Tools:             summarizeMockTools(req.Tools),
		ResponsePlan:      planTag,
		ReceivedUnixUs:    tRecv.UnixMicro(),
		FirstContentUs:    -1,
		EndUs:             -1,
		Status:            http.StatusOK,
		Outcome:           "cancelled",
	}
	if hasPlanOverride {
		ev.TargetTTFTMs = round3(float64(ttft) / float64(time.Millisecond))
	}
	defer func() {
		if ev.EndUs < 0 {
			ev.EndUs = time.Since(tRecv).Microseconds()
		}
		switch ev.Outcome {
		case "ok":
			epRT.completed.Add(1)
		case "http_error":
			epRT.errors.Add(1)
		default:
			epRT.cancelled.Add(1)
		}
		m.recordAttempt(ev)
	}()

	ctx := r.Context()
	// Scripted per-endpoint faults (business traffic only, never corrupting active probes).
	if !isProbe && epRT.spec.FailStatus >= 400 && epRT.spec.FailEvery > 0 && ((int(epBizSeq)-1)%epRT.spec.FailEvery == 0) {
		ev.Status = epRT.spec.FailStatus
		ev.Outcome = "http_error"
		http.Error(w, "synthetic endpoint fault", epRT.spec.FailStatus)
		return
	}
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
	if !sleepCtx(ctx, ttft) {
		m.disconnects.Add(1)
		ev.Status = 499
		ev.Outcome = "cancelled"
		return
	}
	modeTag := extractBracketTag(body, []byte("[mode:"))
	faultTag := extractBracketTag(body, []byte("[fault:"))
	roleDelayMs := 0.0
	if parsed, err := strconv.ParseFloat(extractBracketTag(body, []byte("[role_delay_ms:")), 64); err == nil && parsed > 0 && parsed <= 5000 {
		roleDelayMs = parsed
	}
	splitFrames := extractBracketTag(body, []byte("[split_frames:")) == "1"
	reasoningFrames := 0
	if parsed, err := strconv.Atoi(extractBracketTag(body, []byte("[reasoning_frames:"))); err == nil && parsed > 0 && parsed <= 64 {
		reasoningFrames = parsed
	}
	if modeTag == "reasoning" && reasoningFrames == 0 {
		reasoningFrames = 3
	}
	truncateAfter := -1
	if strings.HasPrefix(faultTag, "truncate_after:") {
		if parsed, err := strconv.Atoi(strings.TrimPrefix(faultTag, "truncate_after:")); err == nil && parsed >= 0 {
			truncateAfter = parsed
		}
	}
	frameContent := func(idx int) string {
		if epRT.spec.FrameSourceTag != "" {
			return fmt.Sprintf("{src:%s}[%06d]", epRT.spec.FrameSourceTag, idx)
		}
		return fmt.Sprintf("[%06d]", idx)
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
		if modeTag == "tool_call" {
			ev.CompletionTokens = 3
			_, _ = fmt.Fprintf(w, `{"id":"chatcmpl-bench","object":"chat.completion","created":0,"model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":null,"tool_calls":[{"id":"call_bench_0","type":"function","function":{"name":"bench_lookup","arguments":"{\"path\":\"/tmp/bench.txt\",\"lines\":42}"}}]},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":16,"completion_tokens":3,"total_tokens":19}}`, model)
		} else {
			_, _ = fmt.Fprintf(w, `{"id":"chatcmpl-bench","object":"chat.completion","created":0,"model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":%q},"finish_reason":"stop"}],"usage":{"prompt_tokens":16,"completion_tokens":1,"total_tokens":17}}`, model, frameContent(0))
		}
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
	epRT.activeStreams.Add(1)
	defer func() {
		epRT.activeStreams.Add(-1)
		m.active.Add(-1)
	}()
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

	// Tool-call streaming modes (complete fragmented args vs half-truncated fault).
	if modeTag == "tool_call" || modeTag == "tool_call_truncated" {
		buf.WriteString(prefix + `{"role":"assistant","content":""},"finish_reason":null}]}` + "\n\n")
		if !writeFlush() {
			ev.Outcome = "cancelled"
			return
		}
		if roleDelayMs > 0 && !sleepCtx(ctx, time.Duration(roleDelayMs*float64(time.Millisecond))) {
			m.disconnects.Add(1)
			ev.Outcome = "cancelled"
			return
		}
		frags := []string{`{"path":`, `"/tmp/bench.txt",`, `"lines":42}`}
		if modeTag == "tool_call_truncated" {
			frags = []string{`{"path":`, `"/tmp/bench.txt","lines":`}
		}
		tFirst := time.Now()
		firstUs := tFirst.Sub(tRecv).Microseconds()
		m.recordTiming(benchID, firstUs)
		ev.FirstContentUs = firstUs
		for idx, frag := range frags {
			if idx > 0 && interval > 0 && !sleepCtx(ctx, interval) {
				m.disconnects.Add(1)
				ev.Outcome = "cancelled"
				return
			}
			fragJSON, _ := json.Marshal(frag)
			buf.Reset()
			if idx == 0 {
				fmt.Fprintf(&buf, `%s{"tool_calls":[{"index":0,"id":"call_bench_0","type":"function","function":{"name":"bench_lookup","arguments":%s}}]},"finish_reason":null}]}`+"\n\n", prefix, string(fragJSON))
			} else {
				fmt.Fprintf(&buf, `%s{"tool_calls":[{"index":0,"function":{"arguments":%s}}]},"finish_reason":null}]}`+"\n\n", prefix, string(fragJSON))
			}
			if !writeFlush() {
				ev.Outcome = "cancelled"
				return
			}
			ev.FramesSent = idx + 1
		}
		buf.Reset()
		buf.WriteString(prefix + `{},"finish_reason":"tool_calls"}]}` + "\n\n")
		if req.StreamOptions != nil && req.StreamOptions.IncludeUsage {
			fmt.Fprintf(&buf, `data: {"id":"chatcmpl-bench","object":"chat.completion.chunk","created":0,"model":%s,"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":%d,"total_tokens":%d}}`+"\n\n", string(modelJSON), len(frags), 16+len(frags))
			ev.PromptTokens = 16
			ev.CompletionTokens = len(frags)
			ev.UsageReported = true
		}
		buf.WriteString("data: [DONE]\n\n")
		endUs := time.Since(tRecv).Microseconds()
		if writeFlush() {
			ev.EndUs = endUs
			ev.Outcome = "ok"
			m.completed.Add(1)
		}
		return
	}

	if roleDelayMs > 0 || reasoningFrames > 0 || splitFrames {
		buf.WriteString(prefix + `{"role":"assistant","content":""},"finish_reason":null}]}` + "\n\n")
		if !writeFlush() {
			ev.Outcome = "cancelled"
			return
		}
		if roleDelayMs > 0 && !sleepCtx(ctx, time.Duration(roleDelayMs*float64(time.Millisecond))) {
			m.disconnects.Add(1)
			ev.Outcome = "cancelled"
			return
		}
		for rIdx := 0; rIdx < reasoningFrames; rIdx++ {
			if rIdx > 0 && interval > 0 && !sleepCtx(ctx, interval) {
				m.disconnects.Add(1)
				ev.Outcome = "cancelled"
				return
			}
			buf.Reset()
			fmt.Fprintf(&buf, `%s{"reasoning_content":"[R%06d]"},"finish_reason":null}]}`+"\n\n", prefix, rIdx)
			if !writeFlush() {
				ev.Outcome = "cancelled"
				return
			}
		}
		if reasoningFrames > 0 && interval > 0 && !sleepCtx(ctx, interval) {
			m.disconnects.Add(1)
			ev.Outcome = "cancelled"
			return
		}
	}

	var tFirst time.Time
	if splitFrames {
		// Split frame 0 (e.g. "[000" + "000]") across two SSE chunks to test reassembly.
		fc0 := frameContent(0)
		splitAt := len(fc0) - 4
		buf.Reset()
		fmt.Fprintf(&buf, `%s{"content":%q},"finish_reason":null}]}`+"\n\n", prefix, fc0[:splitAt])
		if !writeFlush() {
			ev.Outcome = "cancelled"
			return
		}
		buf.Reset()
		fmt.Fprintf(&buf, `%s{"content":%q},"finish_reason":null}]}`+"\n\n", prefix, fc0[splitAt:])
		tFirst = time.Now()
		firstUs := tFirst.Sub(tRecv).Microseconds()
		if !writeFlush() {
			ev.Outcome = "cancelled"
			return
		}
		m.recordTiming(benchID, firstUs)
		ev.FirstContentUs = firstUs
		ev.FramesSent = 1
	} else {
		buf.Reset()
		if roleDelayMs == 0 && reasoningFrames == 0 {
			buf.WriteString(prefix + `{"role":"assistant","content":""},"finish_reason":null}]}` + "\n\n")
		}
		fmt.Fprintf(&buf, `%s{"content":%q},"finish_reason":null}]}`+"\n\n", prefix, frameContent(0))
		// Capture tFirst immediately before flushing frame 0 so mock upstream TTFT is causally
		// bounded above by the client's receipt timestamp even under loopback preemption.
		tFirst = time.Now()
		firstUs := tFirst.Sub(tRecv).Microseconds()
		if !writeFlush() {
			ev.Outcome = "cancelled"
			return
		}
		m.recordTiming(benchID, firstUs)
		ev.FirstContentUs = firstUs
		ev.FramesSent = 1
	}
	if truncateAfter == 1 {
		ev.EndUs = time.Since(tRecv).Microseconds()
		ev.Outcome = "truncated"
		return
	}
	if stallFrame == 0 && stallDur > 0 {
		if !sleepCtx(ctx, stallDur) {
			m.disconnects.Add(1)
			ev.Outcome = "cancelled"
			return
		}
	}

	var timer *time.Timer
	if interval > 0 && nFrames > 1 {
		timer = time.NewTimer(interval)
		defer timer.Stop()
	}
	// The first content event has its own flush. Keep the final token deadline
	// unchanged. Explicit fault injections retain their per-frame boundaries.
	ev.ContentFlushes = 1
	group := max(1, m.framesPerFlush)
	if splitFrames || truncateAfter >= 0 || stallFrame >= 0 {
		group = 1
	}
	for i := 1; i < nFrames; i++ {
		end := min(i+group-1, nFrames-1)
		if truncateAfter > 0 && ev.FramesSent >= truncateAfter {
			ev.EndUs = time.Since(tRecv).Microseconds()
			ev.Outcome = "truncated"
			return
		}
		if interval > 0 {
			if wait := time.Until(tFirst.Add(time.Duration(end) * interval)); wait > 0 {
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
		if splitFrames && i == 1 && i+1 < nFrames {
			// Merge two numbered markers into one SSE chunk to verify logical frame counting.
			fmt.Fprintf(&buf, `%s{"content":%q},"finish_reason":null}]}`+"\n\n", prefix, frameContent(i)+frameContent(i+1))
			if !writeFlush() {
				ev.Outcome = "cancelled"
				return
			}
			ev.FramesSent = i + 2
			i++
		} else {
			for j := i; j <= end; j++ {
				fmt.Fprintf(&buf, `%s{"content":%q},"finish_reason":null}]}`+"\n\n", prefix, frameContent(j))
			}
			i = end
			if !writeFlush() {
				ev.Outcome = "cancelled"
				return
			}
			ev.FramesSent = i + 1
		}
		ev.ContentFlushes++
		if stallFrame == i && stallDur > 0 {
			if !sleepCtx(ctx, stallDur) {
				m.disconnects.Add(1)
				ev.Outcome = "cancelled"
				return
			}
		}
	}

	if faultTag == "trailing_fulltext" {
		var dupBuf strings.Builder
		for i := 0; i < nFrames; i++ {
			fmt.Fprintf(&dupBuf, "[%06d]", i)
		}
		dupJSON, _ := json.Marshal(dupBuf.String())
		buf.Reset()
		fmt.Fprintf(&buf, `%s{"content":%s},"finish_reason":null}]}`+"\n\n", prefix, string(dupJSON))
		if !writeFlush() {
			ev.Outcome = "cancelled"
			return
		}
	}

	buf.Reset()
	buf.WriteString(prefix + `{},"finish_reason":"stop"}]}` + "\n\n")
	if req.StreamOptions != nil && req.StreamOptions.IncludeUsage {
		compTokens := nFrames + reasoningFrames
		fmt.Fprintf(&buf, `data: {"id":"chatcmpl-bench","object":"chat.completion.chunk","created":0,"model":%s,"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":%d,"total_tokens":%d}}`+"\n\n", string(modelJSON), compTokens, 16+compTokens)
		ev.PromptTokens = 16
		ev.CompletionTokens = compTokens
		ev.UsageReported = true
	}
	if faultTag != "omit_done" {
		buf.WriteString("data: [DONE]\n\n")
	}
	if faultTag == "trailing_after_done" {
		buf.WriteString(prefix + `{"content":"[999999]"},"finish_reason":null}]}` + "\n\n")
	}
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
	endpointsFile := fs.String("endpoints-file", "", "optional JSON array of multi-endpoint mock specs (alias, addr, ttft/fault overrides)")
	endpointsOut := fs.String("endpoints-out", "", "optional JSON output file mapping endpoint alias -> bound http://127.0.0.1:<port>")
	ttftMs := fs.Float64("ttft-ms", 200.0, "simulated TTFT ms")
	intervalMs := fs.Float64("frame-interval-ms", 25.0, "frame interval ms")
	frames := fs.Int("frames", 400, "frames per stream")
	framesPerFlush := fs.Int("frames-per-flush", 1, "SSE content events per flush after the first token")
	expectedModel := fs.String("expected-model", "bench-upstream", "model id")
	if err := fs.Parse(args); err != nil {
		return err
	}

	if *framesPerFlush < 1 || *framesPerFlush > 64 {
		return fmt.Errorf("frames-per-flush must be in 1..64")
	}
	m := &mockServer{
		defaultTTFT:     time.Duration(*ttftMs * float64(time.Millisecond)),
		defaultInterval: time.Duration(*intervalMs * float64(time.Millisecond)),
		defaultFrames:   *frames,
		framesPerFlush:  *framesPerFlush,
		expectedModel:   *expectedModel,
		timings:         make(map[string]int64, 4096),
		attemptCounts:   make(map[string]int, 4096),
		events:          make([]mockAttemptEvent, 0, 4096),
		endpoints:       make(map[string]*mockEndpointRuntime),
		endpointURLs:    make(map[string]string),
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
		writeJSON(w, mockStats{
			ActiveStreams:     m.active.Load(),
			TotalRequests:     m.total.Load(),
			BusinessRequests:  m.businessTotal.Load(),
			ProbeRequests:     m.probeTotal.Load(),
			CompletedStreams:  m.completed.Load(),
			ClientDisconnects: m.disconnects.Load(),
			InFlight:          m.inFlight.Load(),
			PeakInFlight:      m.peakInFlight.Load(),
			PerEndpoint:       m.snapshotPerEndpoint(),
		})
	})
	mux.HandleFunc("/__mock__/endpoints", func(w http.ResponseWriter, _ *http.Request) {
		m.endpointsMu.Lock()
		cp := make(map[string]string, len(m.endpointURLs))
		for k, v := range m.endpointURLs {
			cp[k] = v
		}
		m.endpointsMu.Unlock()
		writeJSON(w, cp)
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
	var extraSrvs []*http.Server
	if *endpointsFile != "" {
		rawSpecs, err := os.ReadFile(*endpointsFile)
		if err != nil {
			_ = ln.Close()
			return fmt.Errorf("read endpoints-file %s: %w", *endpointsFile, err)
		}
		var specs []mockEndpointSpec
		if err := json.Unmarshal(rawSpecs, &specs); err != nil {
			_ = ln.Close()
			return fmt.Errorf("parse endpoints-file %s: %w", *endpointsFile, err)
		}
		boundURLs := make(map[string]string, len(specs))
		for _, sp := range specs {
			alias := strings.TrimSpace(sp.Alias)
			if alias == "" {
				_ = ln.Close()
				return fmt.Errorf("endpoints-file entry missing non-empty alias")
			}
			bindAddr := sp.Addr
			if bindAddr == "" {
				bindAddr = "127.0.0.1:0"
			}
			epLn, err := net.Listen("tcp", bindAddr)
			if err != nil {
				_ = ln.Close()
				return fmt.Errorf("listen endpoint %s (%s): %w", alias, bindAddr, err)
			}
			sp.Alias = alias
			epRT := &mockEndpointRuntime{spec: sp}
			m.endpointsMu.Lock()
			m.endpoints[alias] = epRT
			epURL := "http://" + epLn.Addr().String()
			m.endpointURLs[alias] = epURL
			m.endpointsMu.Unlock()
			boundURLs[alias] = epURL

			epMux := http.NewServeMux()
			epMux.HandleFunc("/health", func(w http.ResponseWriter, _ *http.Request) {
				writeJSON(w, map[string]string{"status": "ok", "alias": alias})
			})
			epMux.HandleFunc("/v1/models", modelsHandler)
			epMux.HandleFunc("/models", modelsHandler)
			capturedAlias := alias
			capturedRT := epRT
			epHandler := func(w http.ResponseWriter, r *http.Request) {
				m.handleCompletionsWithEndpoint(w, r, capturedAlias, capturedRT)
			}
			epMux.HandleFunc("/v1/chat/completions", epHandler)
			epMux.HandleFunc("/chat/completions", epHandler)
			epSrv := &http.Server{Handler: epMux, ReadHeaderTimeout: 30 * time.Second, IdleTimeout: 120 * time.Second}
			extraSrvs = append(extraSrvs, epSrv)
			go func(s *http.Server, l net.Listener) {
				_ = s.Serve(l)
			}(epSrv, epLn)
		}
		if *endpointsOut != "" {
			rawOut, err := json.MarshalIndent(boundURLs, "", "  ")
			if err != nil {
				_ = ln.Close()
				return err
			}
			tmpOut := *endpointsOut + ".tmp"
			if err := os.WriteFile(tmpOut, append(rawOut, '\n'), 0o600); err != nil {
				_ = ln.Close()
				return err
			}
			if err := os.Rename(tmpOut, *endpointsOut); err != nil {
				_ = ln.Close()
				return err
			}
		}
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
		for _, es := range extraSrvs {
			_ = es.Shutdown(ctx)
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
	ID                  string   `json:"id"`
	Account             int      `json:"account"`
	WorkerIndex         int      `json:"worker_index"`
	Phase               string   `json:"phase"`
	InWindowStart       bool     `json:"in_window_start"`
	StartUs             int64    `json:"start_us"`
	FirstUs             int64    `json:"first_us"`
	EndUs               int64    `json:"end_us"`
	FinishUnixUs        int64    `json:"finish_unix_us"`
	ClientTTFTUs        int64    `json:"client_ttft_us"`
	Status              int      `json:"status"`
	Result              string   `json:"result"`
	ErrorReason         string   `json:"error_reason,omitempty"`
	FramesSeen          int      `json:"frames_seen"`
	ExpectedFrames      int      `json:"expected_frames"`
	SawDone             bool     `json:"saw_done"`
	SawUsage            bool     `json:"saw_usage"`
	UsagePrompt         int      `json:"usage_prompt"`
	UsageCompletion     int      `json:"usage_completion"`
	MissingFrames       int64    `json:"missing_frames"`
	DupFrames           int64    `json:"dup_frames"`
	OOOFrames           int64    `json:"ooo_frames"`
	WireSSEEvents       int64    `json:"wire_sse_events,omitempty"`
	WireBytes           int64    `json:"wire_bytes,omitempty"`
	RequestBytes        int64    `json:"request_bytes,omitempty"`
	StopReason          string   `json:"stop_reason,omitempty"`
	BlockProtocolErrors int64    `json:"block_protocol_errors,omitempty"`
	WinnerSource        string   `json:"winner_source,omitempty"`
	SourceTags          []string `json:"source_tags,omitempty"`
	Spliced             bool     `json:"spliced,omitempty"`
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
	MissingFrames             int64 `json:"missing_frames"`
	DuplicateFrames           int64 `json:"duplicate_frames"`
	OutOfOrderFrames          int64 `json:"out_of_order_frames"`
	TruncatedStreams          int64 `json:"truncated_streams"`
	StreamReadErrors          int64 `json:"stream_read_errors"`
	MissingUsageStreams       int64 `json:"missing_usage_streams"`
	UsageMismatchStreams      int64 `json:"usage_mismatch_streams"`
	TrailingAfterDoneStreams  int64 `json:"trailing_after_done_streams"`
	BlockProtocolErrors       int64 `json:"block_protocol_errors"`
	StopReasonMismatchStreams int64 `json:"stop_reason_mismatch_streams"`
	SplicedStreams            int64 `json:"spliced_streams,omitempty"`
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
	WireSSEEvents              int64                         `json:"wire_sse_events"`
	WireBytes                  int64                         `json:"wire_bytes"`
	RequestBytesAvg            float64                       `json:"request_bytes_avg"`
	RequestBytesMax            int64                         `json:"request_bytes_max"`
	Protocol                   string                        `json:"protocol,omitempty"`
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
	client *http.Client, targetURLs []string, mockURL, model, protocol, padding string, payloadTemplate []byte, keys []string, count, frames int, intervalMs float64,
) error {
	mockBase := strings.TrimRight(mockURL, "/")
	if mockBase != "" {
		if err := doJSON(client, http.MethodPost, mockBase+"/__mock__/drain", &mockDrainResponse{}); err != nil {
			return fmt.Errorf("pre-drain mock: %w", err)
		}
	}
	epPath := endpointPathForProtocol(protocol)
	endpoints := make([]string, len(targetURLs))
	for i, u := range targetURLs {
		endpoints[i] = strings.TrimRight(u, "/") + epPath
	}
	var wg sync.WaitGroup
	var cancelled atomic.Int64
	var reqBytesSum, reqBytesCount, reqBytesMax atomic.Int64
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
			req, reqBytes, err := newProtocolStreamRequest(ctx, endpoints[targetIdx], protocol, key, model, fmt.Sprintf("disc-w%d-%d", targetIdx, idx), frames, intervalMs, padding, payloadTemplate)
			if err != nil {
				addErr(err.Error())
				return
			}
			reqBytesSum.Add(reqBytes)
			reqBytesCount.Add(1)
			for {
				cur := reqBytesMax.Load()
				if reqBytes <= cur || reqBytesMax.CompareAndSwap(cur, reqBytes) {
					break
				}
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
			expectedNext := 0
			didCancel := false
			prefixErr := ""
			out := consumeProtocolSSE(resp.Body, protocol, 0, func(idx int) bool {
				if idx != expectedNext {
					prefixErr = fmt.Sprintf("w%d:prefix_frame_order:got=%d,expected=%d", targetIdx, idx, expectedNext)
					cancel()
					_ = resp.Body.Close()
					return false
				}
				expectedNext++
				if expectedNext >= 3 {
					didCancel = true
					cancel()
					_ = resp.Body.Close()
					return false
				}
				return true
			})
			if prefixErr != "" {
				addErr(prefixErr)
				return
			}
			if out.BlockProtocolErrors > 0 {
				addErr(fmt.Sprintf("w%d:prefix_protocol_errors=%d", targetIdx, out.BlockProtocolErrors))
				return
			}
			if !didCancel {
				addErr(fmt.Sprintf("w%d:incomplete_prefix:frames=%d", targetIdx, expectedNext))
				return
			}
			cancelled.Add(1)
			reacquireMu.Lock()
			if _, exists := reacquireTargets[targetIdx]; !exists {
				reacquireTargets[targetIdx] = accountIdx
			}
			reacquireMu.Unlock()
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
		req, _, err := newProtocolStreamRequest(ctx, endpoints[targetIdx], protocol, key, model, fmt.Sprintf("reacq-w%d-a%d", targetIdx, accountIdx), 1, 1.0, padding, payloadTemplate)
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
				reacqExpected := 0
				reacqOrderOK := true
				out := consumeProtocolSSE(resp.Body, protocol, 0, func(idx int) bool {
					if idx != reacqExpected {
						reacqOrderOK = false
					}
					reacqExpected++
					return true
				})
				_ = resp.Body.Close()
				if resp.StatusCode == http.StatusOK && reacqOrderOK && reacqExpected == 1 && out.SawDone && out.ReadErr == nil && out.BlockProtocolErrors == 0 && out.StopReason == expectedStopReason(protocol) {
					entry["ok"] = true
				} else {
					reacquireAllOK = false
					if out.ReadErr != nil {
						entry["error"] = out.ReadErr.Error()
					}
				}
			}
		}
		cancel()
		reacquireChecks = append(reacquireChecks, entry)
	}

	var reqBytesAvg float64
	if cnt := reqBytesCount.Load(); cnt > 0 {
		reqBytesAvg = round3(float64(reqBytesSum.Load()) / float64(cnt))
	}

	return json.NewEncoder(os.Stdout).Encode(map[string]any{
		"protocol":                protocol,
		"requested":               count,
		"cancelled_after_frame_2": int(cancelled.Load()),
		"drain_elapsed_ms":        drainElapsedMs,
		"request_bytes_avg":       reqBytesAvg,
		"request_bytes_max":       reqBytesMax.Load(),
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
	protocol                   string
	payloadTemplate            []byte
	slowReadMs                 float64
	model, padding             string
	idPrefix                   string
	concurrency, frames        int
	expectedPromptTokens       int
	intervalMs                 float64
	tMeasureStart, tMeasureEnd time.Time
	stopNewCtx, drainCtx       context.Context
	captureRecords             bool
	requireUsage               bool

	started, completed, withFirst, httpErrs, netErrs, corrupt, drainTO, errCnt         atomic.Int64
	winStarted, winCompleted, winErrCnt                                                atomic.Int64
	active, waiting, winFrames, miss, dup, ooo, trunc, readErrs                        atomic.Int64
	missingUsage, usageMismatch, trailingAfterDone, blockProtoErrs, stopReasonMismatch atomic.Int64
	wireSSEEvents, wireBytes                                                           atomic.Int64
	reqBytesSum, reqBytesCount, reqBytesMax                                            atomic.Int64
	activeStreamNs                                                                     atomic.Int64
	maxStallUs                                                                         atomic.Int64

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

	req, reqBytes, err := newProtocolStreamRequest(s.drainCtx, s.endpoints[targetIdx], s.protocol, apiKey, s.model, benchID, s.frames, s.intervalMs, s.padding, s.payloadTemplate)
	if err != nil {
		reason := "build_err:" + compactString(err.Error(), 120)
		rec.Result = "build_err"
		rec.ErrorReason = reason
		s.recordErr(&s.netErrs, reqInWin, "build_err", reason)
		return !sleepCtx(s.stopNewCtx, 25*time.Millisecond)
	}
	rec.RequestBytes = reqBytes
	s.reqBytesSum.Add(reqBytes)
	s.reqBytesCount.Add(1)
	for {
		cur := s.reqBytesMax.Load()
		if reqBytes <= cur || s.reqBytesMax.CompareAndSwap(cur, reqBytes) {
			break
		}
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
	sseOut := consumeProtocolSSE(resp.Body, s.protocol, s.slowReadMs, func(idx int) bool {
		now := time.Now()
		inWin := !now.Before(s.tMeasureStart) && now.Before(s.tMeasureEnd)
		isValidNewFrame := false
		switch {
		case idx == expectedNext:
			expectedNext++
			isValidNewFrame = true
		case idx > expectedNext:
			d := int64(idx - expectedNext)
			s.miss.Add(d)
			sMiss += d
			expectedNext = idx + 1
			isValidNewFrame = true
		case idx == expectedNext-1:
			s.dup.Add(1)
			sDup++
		default:
			s.ooo.Add(1)
			sOOO++
		}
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
		} else if inWin && isValidNewFrame {
			gapUs := now.Sub(prevTime).Microseconds()
			s.itlHist.Record(float64(gapUs) / 1000.0)
			s.updateMaxStall(gapUs)
		}
		if isValidNewFrame {
			framesSeen++
			if inWin {
				s.winFrames.Add(1)
				streamWinFrames++
			}
			prevTime = now
		}
		return true
	})
	sawDone, sawUsage, trailingAfterDone := sseOut.SawDone, sseOut.SawUsage, sseOut.TrailingAfterDone
	promptTok, compTok, readErr := sseOut.PromptTokens, sseOut.CompletionTokens, sseOut.ReadErr
	s.wireSSEEvents.Add(sseOut.WireEvents)
	s.wireBytes.Add(sseOut.WireBytes)
	if sseOut.BlockProtocolErrors > 0 {
		s.blockProtoErrs.Add(sseOut.BlockProtocolErrors)
	}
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
	rec.WireSSEEvents = sseOut.WireEvents
	rec.WireBytes = sseOut.WireBytes
	rec.StopReason = sseOut.StopReason
	rec.BlockProtocolErrors = sseOut.BlockProtocolErrors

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
	case sseOut.BlockProtocolErrors > 0:
		reason := fmt.Sprintf("protocol_block_error:count=%d", sseOut.BlockProtocolErrors)
		rec.Result = "corrupt"
		rec.ErrorReason = reason
		s.recordErr(&s.corrupt, reqInWin, "protocol_block_error", reason)
	case trailingAfterDone:
		rec.Result = "corrupt"
		rec.ErrorReason = "trailing_data_after_done"
		s.trailingAfterDone.Add(1)
		s.recordErr(&s.corrupt, reqInWin, "trailing_after_done", "trailing_data_after_done")
	case sseOut.StopReason != expectedStopReason(s.protocol):
		reason := fmt.Sprintf("stop_reason_mismatch:got=%q,expected=%q", sseOut.StopReason, expectedStopReason(s.protocol))
		rec.Result = "stop_reason_mismatch"
		rec.ErrorReason = reason
		s.stopReasonMismatch.Add(1)
		s.recordErr(&s.corrupt, reqInWin, "stop_reason_mismatch", reason)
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
	protocolRaw := fs.String("protocol", "chat", "client protocol: chat or messages")
	payloadTemplatePath := fs.String("payload-template", "", "optional pre-built JSON payload template containing __BENCH_TAG__")
	slowReadMs := fs.Float64("slow-read-ms", 0.0, "optional per-SSE-event client read delay in ms")
	disconnectCount := fs.Int("disconnect-count", 0, "if >0, run disconnect check instead of load")
	if err := fs.Parse(args); err != nil {
		return err
	}
	proto, err := normalizeProtocol(*protocolRaw)
	if err != nil {
		return err
	}
	payloadTmpl, err := loadPayloadTemplate(*payloadTemplatePath)
	if err != nil {
		return err
	}
	if *slowReadMs < 0 {
		return errors.New("--slow-read-ms must be >= 0")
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
		discPadding := buildPromptPadding(*promptBytes)
		if discPadding == "" {
			discPadding = "cancel check"
		}
		return runDisconnectCheck(client, targetBases, *mockURL, *model, proto, discPadding, payloadTmpl, keys, *disconnectCount, *frames, *intervalMs)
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

	epPath := endpointPathForProtocol(proto)
	endpoints := make([]string, len(targetBases))
	for i, base := range targetBases {
		endpoints[i] = base + epPath
	}

	st := &loadState{
		client:               client,
		endpoints:            endpoints,
		protocol:             proto,
		payloadTemplate:      payloadTmpl,
		slowReadMs:           *slowReadMs,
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

	var reqBytesAvg float64
	if cnt := st.reqBytesCount.Load(); cnt > 0 {
		reqBytesAvg = round3(float64(st.reqBytesSum.Load()) / float64(cnt))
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
		WireSSEEvents: st.wireSSEEvents.Load(), WireBytes: st.wireBytes.Load(),
		RequestBytesAvg: reqBytesAvg, RequestBytesMax: st.reqBytesMax.Load(), Protocol: proto,
		ClientTTFTMs: clientTTFT, AddedTTFTMs: addedTTFT, WarmupAddedTTFTMs: st.pairer.warmup.Summary(),
		AddedTTFTInWindowOnly: true, NegativeAddedTTFTCount: negAdded, MinAddedTTFTMs: minAddedMs,
		MultiAttemptCount: multiAttempt, UpstreamAttemptsTotal: upstreamTotal,
		ITLMs: st.itlHist.Summary(), MaxStallMs: round3(float64(st.maxStallUs.Load()) / 1000.0),
		Integrity: integrityReport{
			MissingFrames:             st.miss.Load(),
			DuplicateFrames:           st.dup.Load(),
			OutOfOrderFrames:          st.ooo.Load(),
			TruncatedStreams:          st.trunc.Load(),
			StreamReadErrors:          st.readErrs.Load(),
			MissingUsageStreams:       st.missingUsage.Load(),
			UsageMismatchStreams:      st.usageMismatch.Load(),
			TrailingAfterDoneStreams:  st.trailingAfterDone.Load(),
			BlockProtocolErrors:       st.blockProtoErrs.Load(),
			StopReasonMismatchStreams: st.stopReasonMismatch.Load(),
			SplicedStreams:            0,
		},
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
		fmt.Fprintln(os.Stderr, "usage: gateway_bench_engine <mock|load|requests|mixed|version> [flags]")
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
	case "mixed":
		err = runMixed(os.Args[2:])
	case "version":
		err = runVersion()
	default:
		err = fmt.Errorf("unknown subcommand %q (expected mock, load, requests, mixed or version)", os.Args[1])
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
	WorkerIndex               int    `json:"WorkerIndex"`
	Phase                     string `json:"Phase,omitempty"`
	Stage                     string `json:"Stage,omitempty"`
	Plan, Dispatch, Sent, End int64  // microseconds relative to window start
	FirstContent              int64  `json:"FirstContent,omitempty"` // microseconds relative to window start at first content frame (or JSON body complete)
	Finish                    int64  // Unix microseconds for matching gateway persistence
	Status                    int
	Result                    string
	Active                    int
	FramesSeen                int      `json:"FramesSeen,omitempty"`
	SawDone                   bool     `json:"SawDone,omitempty"`
	SawUsage                  bool     `json:"SawUsage,omitempty"`
	UsagePrompt               int      `json:"UsagePrompt,omitempty"`
	UsageCompletion           int      `json:"UsageCompletion,omitempty"`
	RequestBytes              int64    `json:"RequestBytes,omitempty"`
	WireSSEEvents             int64    `json:"WireSSEEvents,omitempty"`
	WireBytes                 int64    `json:"WireBytes,omitempty"`
	StopReason                string   `json:"StopReason,omitempty"`
	WinnerSource              string   `json:"WinnerSource,omitempty"`
	SourceTags                []string `json:"SourceTags,omitempty"`
	Spliced                   bool     `json:"Spliced,omitempty"`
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
	WireSSEEvents       int64          `json:"wire_sse_events"`
	WireBytes           int64          `json:"wire_bytes"`
	RequestBytesAvg     float64        `json:"request_bytes_avg"`
	RequestBytesMax     int64          `json:"request_bytes_max"`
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
	protocolRaw := fs.String("protocol", "chat", "client protocol: chat or messages")
	payloadTemplatePath := fs.String("payload-template", "", "optional pre-built JSON payload template containing __BENCH_TAG__")
	timeout := fs.Int("timeout-ms", 15000, "client timeout")
	if err := fs.Parse(args); err != nil {
		return err
	}
	proto, err := normalizeProtocol(*protocolRaw)
	if err != nil {
		return err
	}
	payloadTmpl, err := loadPayloadTemplate(*payloadTemplatePath)
	if err != nil {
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
			var raw []byte
			if len(payloadTmpl) > 0 {
				raw = bytes.Replace(payloadTmpl, []byte(payloadTagPlaceholder), []byte(tag), 1)
			} else {
				padLen := *size - len(tag)
				if padLen < 0 {
					padLen = 0
				}
				maxTok := 8
				if proto == "messages" {
					maxTok = 64
				}
				raw = marshalProtocolBody(proto, *model, tag+padding[:padLen], *frames > 0, maxTok)
			}
			a.RequestBytes = int64(len(raw))
			req, err := http.NewRequest("POST", originBase+endpointPathForProtocol(proto), bytes.NewReader(raw))
			if err != nil {
				a.Result = "invalid_request"
				return
			}
			applyProtocolHeaders(req, proto, keys[a.Account], a.ID)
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
				sseOut := consumeProtocolSSE(resp.Body, proto, 0, func(idx int) bool {
					if !sawFirst {
						sawFirst = true
						a.FirstContent = time.Since(start).Microseconds()
					}
					switch {
					case idx == expectedNext:
						expectedNext++
						framesSeen++
					case idx > expectedNext:
						sMiss += int64(idx - expectedNext)
						expectedNext = idx + 1
						framesSeen++
					case idx == expectedNext-1:
						sDup++
					default:
						sOOO++
					}
					return true
				})
				a.FramesSeen = framesSeen
				a.SawDone = sseOut.SawDone
				a.SawUsage = sseOut.SawUsage
				a.WireSSEEvents = sseOut.WireEvents
				a.WireBytes = sseOut.WireBytes
				a.StopReason = sseOut.StopReason
				if sseOut.SawUsage {
					a.UsagePrompt = sseOut.PromptTokens
					a.UsageCompletion = sseOut.CompletionTokens
				}
				if sseOut.ReadErr != nil {
					a.Result = "read"
					return
				}
				if !sseOut.SawDone || sseOut.TrailingAfterDone || sseOut.BlockProtocolErrors > 0 || sseOut.StopReason != expectedStopReason(proto) || framesSeen != *frames || expectedNext != *frames || sMiss > 0 || sDup > 0 || sOOO > 0 {
					return
				}
				if *requireUsage && (!sseOut.SawUsage || sseOut.PromptTokens != 16 || sseOut.CompletionTokens != *frames) {
					return
				}
			} else {
				data, err := io.ReadAll(resp.Body)
				if err != nil {
					a.Result = "read"
					return
				}
				a.WireBytes = int64(len(data))
				a.FirstContent = time.Since(start).Microseconds()
				okBody, sawUsage, pTok, cTok, _ := parseNonStreamProtocolResponse(data, proto, *requireUsage, 16, false)
				if sawUsage {
					a.SawUsage = true
					a.UsagePrompt = pTok
					a.UsageCompletion = cTok
				}
				if !okBody {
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
		var wireEventsSum, wireBytesSum, reqBytesSum, reqBytesCnt, reqBytesMax int64
		perWorkerCounts := make(map[string]int, len(targetOrigins))
		for i := range targetOrigins {
			perWorkerCounts[fmt.Sprintf("w%d", i)] = 0
		}
		for i := range rows {
			wireEventsSum += rows[i].WireSSEEvents
			wireBytesSum += rows[i].WireBytes
			if rows[i].RequestBytes > 0 {
				reqBytesSum += rows[i].RequestBytes
				reqBytesCnt++
				if rows[i].RequestBytes > reqBytesMax {
					reqBytesMax = rows[i].RequestBytes
				}
			}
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
		var reqBytesAvg float64
		if reqBytesCnt > 0 {
			reqBytesAvg = round3(float64(reqBytesSum) / float64(reqBytesCnt))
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
			WireSSEEvents:       wireEventsSum,
			WireBytes:           wireBytesSum,
			RequestBytesAvg:     reqBytesAvg,
			RequestBytesMax:     reqBytesMax,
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

// ---------------------------------------------------------------------------
// Subcommand: mixed (single monotonic clock, independent long & short states)
// ---------------------------------------------------------------------------

type shortStageDef struct {
	Name        string  `json:"name"`
	Rate        int     `json:"rate"`
	DurationSec float64 `json:"duration_sec"`
	StartUs     int64   `json:"start_us"`
	EndUs       int64   `json:"end_us"`
	Planned     int     `json:"planned"`
}

type distSummaryMs struct {
	N    int      `json:"n"`
	P50  *float64 `json:"p50"`
	P95  *float64 `json:"p95"`
	P99  *float64 `json:"p99"`
	P999 *float64 `json:"p999"`
	Max  *float64 `json:"max"`
}

func computeDistMs(valuesUs []int64) distSummaryMs {
	n := len(valuesUs)
	if n == 0 {
		return distSummaryMs{}
	}
	cp := make([]int64, n)
	copy(cp, valuesUs)
	sort.Slice(cp, func(i, j int) bool { return cp[i] < cp[j] })
	pick := func(q float64) *float64 {
		idx := int(math.Ceil(q*float64(n))) - 1
		if idx < 0 {
			idx = 0
		}
		if idx >= n {
			idx = n - 1
		}
		v := round4(float64(cp[idx]) / 1000.0)
		return &v
	}
	return distSummaryMs{
		N:    n,
		P50:  pick(0.50),
		P95:  pick(0.95),
		P99:  pick(0.99),
		P999: pick(0.999),
		Max:  pick(1.0),
	}
}

func parseShortStages(raw string, defaultRate int, durationSec float64) ([]shortStageDef, float64, error) {
	if strings.TrimSpace(raw) == "" {
		if defaultRate < 0 || defaultRate > 100000 {
			return nil, 0, errors.New("short-rate must be in 0..100000")
		}
		planned := int(math.Round(float64(defaultRate) * durationSec))
		if defaultRate == 0 {
			planned = 0
		}
		endUs := int64(math.Round(durationSec * 1_000_000.0))
		return []shortStageDef{{
			Name:        "steady",
			Rate:        defaultRate,
			DurationSec: durationSec,
			StartUs:     0,
			EndUs:       endUs,
			Planned:     planned,
		}}, durationSec, nil
	}
	parts := strings.Split(raw, ",")
	stages := make([]shortStageDef, 0, len(parts))
	var cursorUs int64
	var totalSec float64
	seenNames := make(map[string]bool)
	for _, part := range parts {
		part = strings.TrimSpace(part)
		if part == "" {
			continue
		}
		fields := strings.Split(part, ":")
		if len(fields) != 3 {
			return nil, 0, fmt.Errorf("invalid short stage %q (expected name:rate:sec)", part)
		}
		name := strings.TrimSpace(fields[0])
		if name == "" || !isValidBenchID(name) || seenNames[name] {
			return nil, 0, fmt.Errorf("invalid or duplicate stage name %q", name)
		}
		seenNames[name] = true
		rate, err1 := strconv.Atoi(strings.TrimSpace(fields[1]))
		dur, err2 := strconv.ParseFloat(strings.TrimSpace(fields[2]), 64)
		if err1 != nil || err2 != nil || rate < 0 || rate > 100000 || dur <= 0 || dur > 3600 {
			return nil, 0, fmt.Errorf("invalid stage values in %q", part)
		}
		durUs := int64(math.Round(dur * 1_000_000.0))
		planned := 0
		if rate > 0 {
			planned = int(math.Round(float64(rate) * dur))
		}
		stages = append(stages, shortStageDef{
			Name:        name,
			Rate:        rate,
			DurationSec: dur,
			StartUs:     cursorUs,
			EndUs:       cursorUs + durUs,
			Planned:     planned,
		})
		cursorUs += durUs
		totalSec += dur
	}
	if len(stages) == 0 {
		return nil, 0, errors.New("short-stages parsed zero stages")
	}
	return stages, totalSec, nil
}

type mixedSlotTracker struct {
	active          atomic.Bool
	lastFrameUnixNs atomic.Int64
	streamMaxSilUs  atomic.Int64
}

func (t *mixedSlotTracker) updateSilenceUs(us int64) {
	if us <= 0 {
		return
	}
	for {
		cur := t.streamMaxSilUs.Load()
		if us <= cur || t.streamMaxSilUs.CompareAndSwap(cur, us) {
			return
		}
	}
}

type mixedTimelinePoint struct {
	bucketStartUs      int64
	bucketEndUs        int64
	BucketStartS       float64 `json:"bucket_start_s"`
	ElapsedS           float64 `json:"elapsed_s"`
	ShortStage         string  `json:"short_stage"`
	LongActiveStreams  int64   `json:"long_active_streams"`
	LongWaitingTTFT    int64   `json:"long_waiting_ttft"`
	LongWindowFrames   int64   `json:"long_window_frames"`
	LongCompletions    int64   `json:"long_completions"`
	LongCompletionsSec int64   `json:"long_completions_sec"`
	LongErrors         int64   `json:"long_errors"`
	LongMaxSilenceMs   float64 `json:"long_max_silence_ms"`
	ShortScheduled     int64   `json:"short_scheduled"`
	ShortScheduledSec  int64   `json:"short_scheduled_sec"`
	ShortSent          int64   `json:"short_sent"`
	ShortSentSec       int64   `json:"short_sent_sec"`
	ShortOK            int64   `json:"short_ok"`
	ShortOKSec         int64   `json:"short_ok_sec"`
	ShortDropped       int64   `json:"short_dropped"`
	ShortDroppedSec    int64   `json:"short_dropped_sec"`
	ShortLateCutoff    int64   `json:"short_late_cutoff"`
	ShortLateCutoffSec int64   `json:"short_late_cutoff_sec"`
	ShortInFlight      int64   `json:"short_in_flight"`
	ShortErrors        int64   `json:"short_errors"`
	ShortErrorsSec     int64   `json:"short_errors_sec"`
	ShortPolicyRejects int64   `json:"short_policy_rejects"`
	ShortResourceErrs  int64   `json:"short_resource_errors"`
}

type mixedLongSummary struct {
	Active                    bool                          `json:"active"`
	Concurrency               int                           `json:"concurrency"`
	Pattern                   string                        `json:"pattern"`
	TargetTTFTMs              float64                       `json:"target_ttft_ms"`
	TargetFrames              int                           `json:"target_frames"`
	TargetIntervalMs          float64                       `json:"target_frame_interval_ms"`
	TargetFramesPerSec        float64                       `json:"target_frames_per_sec"`
	RequestsStarted           int64                         `json:"requests_started"`
	StreamsCompleted          int64                         `json:"streams_completed"`
	StreamsWithFirstToken     int64                         `json:"streams_with_first_token"`
	HTTPErrors                int64                         `json:"http_errors"`
	NetErrors                 int64                         `json:"net_errors"`
	CorruptOrTruncatedStreams int64                         `json:"corrupt_or_truncated_streams"`
	DrainTimedOut             int64                         `json:"drain_timed_out"`
	ErrorCount                int64                         `json:"error_count"`
	ErrorRate                 float64                       `json:"error_rate"`
	WindowRequestsStarted     int64                         `json:"window_requests_started"`
	WindowStreamsCompleted    int64                         `json:"window_streams_completed"`
	WindowCompletionsInWindow int64                         `json:"window_completions_in_window"`
	PeakCompletionsPerSec     int64                         `json:"peak_completions_per_sec"`
	WindowErrorCount          int64                         `json:"window_error_count"`
	WindowErrorRate           float64                       `json:"window_error_rate"`
	PolicyRejects             int64                         `json:"policy_rejects"`
	ResourceErrors            int64                         `json:"resource_errors"`
	StatusCounts              map[string]int64              `json:"status_counts"`
	ErrorReasons              map[string]int64              `json:"error_reasons"`
	AvgActiveStreams          float64                       `json:"avg_active_streams"`
	ExactAvgActiveStreams     float64                       `json:"exact_avg_active_streams"`
	ActiveStreamNs            int64                         `json:"active_stream_ns"`
	ActiveStreamSeconds       float64                       `json:"active_stream_seconds"`
	PeakActiveStreams         int64                         `json:"peak_active_streams"`
	AvgWaitingTTFT            float64                       `json:"avg_waiting_ttft"`
	PeakWaitingTTFT           int64                         `json:"peak_waiting_ttft"`
	WindowFrames              int64                         `json:"window_frames"`
	DeliveredFramesPerSec     float64                       `json:"delivered_frames_per_sec"`
	WireSSEEvents             int64                         `json:"wire_sse_events"`
	WireBytes                 int64                         `json:"wire_bytes"`
	RequestBytesAvg           float64                       `json:"request_bytes_avg"`
	RequestBytesMax           int64                         `json:"request_bytes_max"`
	ClientTTFTMs              percentileSummary             `json:"client_ttft_ms"`
	AddedTTFTMs               percentileSummary             `json:"added_ttft_ms"`
	WarmupAddedTTFTMs         percentileSummary             `json:"warmup_added_ttft_ms"`
	NegativeAddedTTFTCount    int64                         `json:"negative_added_ttft_count"`
	MinAddedTTFTMs            *float64                      `json:"min_added_ttft_ms,omitempty"`
	MultiAttemptCount         int64                         `json:"multi_attempt_count"`
	UpstreamAttemptsTotal     int64                         `json:"upstream_attempts_total"`
	ITLMs                     fullPercentileSummary         `json:"itl_ms"`
	PerStreamMaxStallMs       fullPercentileSummary         `json:"per_stream_max_stall_ms"`
	MaxStallMs                float64                       `json:"max_stall_ms"`
	MaxSilenceMs              float64                       `json:"max_silence_ms"`
	Integrity                 integrityReport               `json:"integrity"`
	PerWorker                 map[string]*workerLoadSummary `json:"per_worker,omitempty"`
}

type mixedShortStageSummary struct {
	Name              string         `json:"name"`
	TargetRPS         int            `json:"target_rps"`
	DurationSec       float64        `json:"duration_sec"`
	ExpectedScheduled int            `json:"expected_scheduled"`
	Scheduled         int            `json:"scheduled"`
	Sent              int            `json:"sent"`
	SentInStage       int            `json:"sent_in_stage"`
	CompletedInStage  int            `json:"completed_in_stage"`
	OK                int            `json:"ok"`
	Dropped           int            `json:"dropped"`
	LateCutoff        int            `json:"late_cutoff"`
	LateWrites        int            `json:"late_writes"`
	DrainTimedOut     int            `json:"drain_timed_out"`
	PolicyRejects     int            `json:"policy_rejects"`
	ResourceErrors    int            `json:"resource_errors"`
	ScheduledRPS      float64        `json:"scheduled_rps"`
	SentRPS           float64        `json:"sent_rps"`
	CompleteRPS       float64        `json:"complete_rps"`
	CohortRPS         float64        `json:"cohort_rps"`
	Goodput           float64        `json:"goodput"`
	PeakInFlight      int            `json:"peak_in_flight"`
	Outcomes          map[string]int `json:"outcomes"`
	SchedulerMs       distSummaryMs  `json:"scheduler_ms"`
	ClientQueueMs     distSummaryMs  `json:"client_queue_ms"`
	ClientTTFTMs      distSummaryMs  `json:"client_ttft_ms"`
	E2EMs             distSummaryMs  `json:"e2e_ms"`
	AddedTTFTMs       distSummaryMs  `json:"added_ttft_ms"`
	AddedE2EMs        distSummaryMs  `json:"added_e2e_ms"`
}

type mixedShortSummary struct {
	Active                 bool                     `json:"active"`
	ConfiguredRate         int                      `json:"configured_rate"`
	TargetTTFTMs           float64                  `json:"target_ttft_ms"`
	TargetFrames           int                      `json:"target_frames"`
	TargetIntervalMs       float64                  `json:"target_frame_interval_ms"`
	SLOMs                  int                      `json:"slo_ms"`
	InFlightLimit          int                      `json:"in_flight_limit"`
	Stages                 []shortStageDef          `json:"stages"`
	ExpectedScheduled      int                      `json:"expected_scheduled"`
	Scheduled              int                      `json:"scheduled"`
	WarmupSent             int                      `json:"warmup_sent"`
	Sent                   int                      `json:"sent"`
	SentInWindow           int                      `json:"sent_in_window"`
	CompletedInWindow      int                      `json:"completed_in_window"`
	OK                     int                      `json:"ok"`
	Dropped                int                      `json:"dropped"`
	LateCutoff             int                      `json:"late_cutoff"`
	LateWrites             int                      `json:"late_writes"`
	DrainTimedOut          int                      `json:"drain_timed_out"`
	ScheduleMissCount      int                      `json:"schedule_miss_count"`
	PolicyRejects          int                      `json:"policy_rejects"`
	ResourceErrors         int                      `json:"resource_errors"`
	ScheduledRPS           float64                  `json:"scheduled_rps"`
	SentRPS                float64                  `json:"sent_rps"`
	CompleteRPS            float64                  `json:"complete_rps"`
	CohortRPS              float64                  `json:"cohort_rps"`
	Goodput                float64                  `json:"goodput"`
	PeakInFlight           int                      `json:"peak_in_flight"`
	WireSSEEvents          int64                    `json:"wire_sse_events"`
	WireBytes              int64                    `json:"wire_bytes"`
	RequestBytesAvg        float64                  `json:"request_bytes_avg"`
	RequestBytesMax        int64                    `json:"request_bytes_max"`
	Outcomes               map[string]int           `json:"outcomes"`
	SchedulerMs            distSummaryMs            `json:"scheduler_ms"`
	ClientQueueMs          distSummaryMs            `json:"client_queue_ms"`
	ClientTTFTMs           distSummaryMs            `json:"client_ttft_ms"`
	E2EMs                  distSummaryMs            `json:"e2e_ms"`
	AddedTTFTMs            distSummaryMs            `json:"added_ttft_ms"`
	AddedE2EMs             distSummaryMs            `json:"added_e2e_ms"`
	PairedOKCount          int                      `json:"paired_ok_count"`
	UnpairedOKCount        int                      `json:"unpaired_ok_count"`
	MultiAttemptExcluded   int                      `json:"multi_attempt_excluded"`
	InvalidPairingCount    int                      `json:"invalid_pairing_count"`
	NegativeAddedTTFTCount int                      `json:"negative_added_ttft_count"`
	MinAddedTTFTMs         *float64                 `json:"min_added_ttft_ms,omitempty"`
	NegativeAddedE2ECount  int                      `json:"negative_added_e2e_count"`
	MinAddedE2EMs          *float64                 `json:"min_added_e2e_ms,omitempty"`
	PerStage               []mixedShortStageSummary `json:"per_stage"`
	PerWorker              map[string]int           `json:"per_worker,omitempty"`
}

type responsePlanAudit struct {
	LongEvents          int            `json:"long_events"`
	ShortEvents         int            `json:"short_events"`
	LongPlanCounts      map[string]int `json:"long_plan_counts"`
	ShortPlanCounts     map[string]int `json:"short_plan_counts"`
	LongUpstreamTTFTMs  distSummaryMs  `json:"long_upstream_ttft_ms"`
	ShortUpstreamTTFTMs distSummaryMs  `json:"short_upstream_ttft_ms"`
	PlanMismatches      int            `json:"plan_mismatches"`
}

type mixedReport struct {
	Prefix                     string                     `json:"prefix"`
	ConfiguredWindowSec        float64                    `json:"configured_window_sec"`
	MeasuredWindowSec          float64                    `json:"measured_window_sec"`
	MeasuredWindowNs           int64                      `json:"measured_window_ns"`
	WindowStartUnixUs          int64                      `json:"window_start_unix_us"`
	WindowEndUnixUs            int64                      `json:"window_end_unix_us"`
	RampSec                    float64                    `json:"ramp_sec"`
	DrainTimeoutSec            float64                    `json:"drain_timeout_sec"`
	ActualDrainSec             float64                    `json:"actual_drain_sec"`
	ValidRun                   bool                       `json:"valid_run"`
	InvalidReasons             []string                   `json:"invalid_reasons"`
	Long                       mixedLongSummary           `json:"long"`
	Short                      mixedShortSummary          `json:"short"`
	ResponsePlanAudit          responsePlanAudit          `json:"response_plan_audit"`
	Timeline                   []mixedTimelinePoint       `json:"timeline,omitempty"`
	MockDroppedTimings         int64                      `json:"mock_dropped_timings"`
	MockDroppedEvents          int64                      `json:"mock_dropped_events"`
	MockAfterDrain             mockStats                  `json:"mock_after_drain"`
	WindowTelemetry            json.RawMessage            `json:"window_telemetry,omitempty"`
	PostDrainTelemetry         json.RawMessage            `json:"post_drain_telemetry,omitempty"`
	ResetTelemetryByWorker     map[string]json.RawMessage `json:"reset_telemetry_by_worker,omitempty"`
	WindowTelemetryByWorker    map[string]json.RawMessage `json:"window_telemetry_by_worker,omitempty"`
	PostDrainTelemetryByWorker map[string]json.RawMessage `json:"post_drain_telemetry_by_worker,omitempty"`
	TelemetryResetSkewMs       float64                    `json:"telemetry_reset_skew_ms,omitempty"`
	TelemetryBarrierSkewMs     float64                    `json:"telemetry_barrier_skew_ms,omitempty"`
}

func newMixedLongRequest(
	ctx context.Context,
	endpoint, protocol, apiKey, model, benchID string,
	frames int,
	ttftMs, intervalMs float64,
	padding, stallSpec string,
	payloadTemplate []byte,
) (*http.Request, int64, error) {
	stallTag := ""
	if stallSpec != "" {
		stallTag = fmt.Sprintf("[stall_after_frame:%s]", stallSpec)
	}
	tag := fmt.Sprintf(
		"[bench_id:%s][plan:long][ttft_ms:%.3f][frames:%d][interval_ms:%.3f]%s",
		benchID, ttftMs, frames, intervalMs, stallTag,
	)
	var body []byte
	if len(payloadTemplate) > 0 {
		body = bytes.Replace(payloadTemplate, []byte(payloadTagPlaceholder), []byte(tag), 1)
	} else {
		body = marshalProtocolBody(protocol, model, tag+" "+padding, true, max(64, frames*4))
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(body))
	if err != nil {
		return nil, 0, err
	}
	applyProtocolHeaders(req, protocol, apiKey, benchID)
	return req, int64(len(body)), nil
}

func newMixedShortRequest(
	ctx context.Context,
	endpoint, protocol, apiKey, model, benchID string,
	frames int,
	ttftMs, intervalMs float64,
	promptBytes int,
	padding string,
	payloadTemplate []byte,
) (*http.Request, int64, error) {
	var tag string
	if frames > 0 {
		tag = fmt.Sprintf("[bench_id:%s][plan:short][ttft_ms:%.3f][frames:%d][interval_ms:%.3f]", benchID, ttftMs, frames, intervalMs)
	} else {
		tag = fmt.Sprintf("[bench_id:%s][plan:short][ttft_ms:%.3f]", benchID, ttftMs)
	}
	var raw []byte
	if len(payloadTemplate) > 0 {
		raw = bytes.Replace(payloadTemplate, []byte(payloadTagPlaceholder), []byte(tag), 1)
	} else {
		padLen := promptBytes - len(tag)
		if padLen < 0 {
			padLen = 0
		}
		if padLen > len(padding) {
			padLen = len(padding)
		}
		maxTok := 8
		if protocol == "messages" {
			maxTok = 64
		}
		raw = marshalProtocolBody(protocol, model, tag+padding[:padLen], frames > 0, maxTok)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(raw))
	if err != nil {
		return nil, 0, err
	}
	applyProtocolHeaders(req, protocol, apiKey, benchID)
	return req, int64(len(raw)), nil
}

func runMixed(args []string) error {
	fs := flag.NewFlagSet("mixed", flag.ContinueOnError)
	targetURL := fs.String("url", "", "gateway or mock base URL")
	targetURLsCSV := fs.String("urls", "", "comma-separated gateway base URLs for multi-worker ports mode")
	mockURL := fs.String("mock-url", "", "mock provider URL for single-coordinator events and TTFT pairing")
	telemetryURL := fs.String("telemetry-url", "", "optional gateway URL for synchronized telemetry")
	telemetryURLsCSV := fs.String("telemetry-urls", "", "comma-separated gateway URLs for synchronized multi-worker telemetry")
	model := fs.String("model", "bench-chat", "model id")
	keysFile := fs.String("keys-file", "", "shared API keys file")
	longKeysFile := fs.String("long-keys-file", "", "optional independent API keys file for long streams")
	shortKeysFile := fs.String("short-keys-file", "", "optional independent API keys file for short requests")
	longAccountBase := fs.Int("long-account-base", 0, "account index offset into DB owners for long streams")
	shortAccountBase := fs.Int("short-account-base", 0, "account index offset into DB owners for short requests")
	prefix := fs.String("prefix", "", "unique ASCII prefix for bench_id")
	longRecordsFile := fs.String("long-records-file", "", "optional path to write per-request long stream records JSON")
	shortRecordsFile := fs.String("short-records-file", "", "optional path to write per-request short arrival records JSON")
	mockEventsFile := fs.String("mock-events-file", "", "optional path to write mock attempt events JSON")
	requireUsage := fs.Bool("require-usage", true, "require final usage matching expected tokens")
	expectedPromptTokens := fs.Int("expected-prompt-tokens", 16, "expected prompt_tokens in usage")
	protocolRaw := fs.String("protocol", "chat", "client protocol: chat or messages")
	longPayloadTemplatePath := fs.String("long-payload-template", "", "optional JSON payload template for long streams")
	shortPayloadTemplatePath := fs.String("short-payload-template", "", "optional JSON payload template for short requests")

	rampSec := fs.Float64("ramp-sec", 5.0, "ramp-up seconds before steady window T0")
	durationSec := fs.Float64("duration-sec", 12.0, "steady-state measurement seconds [T0, T1)")
	drainTimeoutSec := fs.Float64("drain-timeout-sec", 0.0, "max graceful drain seconds (0=auto)")

	longConc := fs.Int("long-concurrency", 0, "concurrent long streaming slots (0=short-only control)")
	longFrames := fs.Int("long-frames", 400, "numbered content frames per long stream")
	longTTFTMs := fs.Float64("long-ttft-ms", 200.0, "mock TTFT ms for long streams")
	longIntervalMs := fs.Float64("long-frame-interval-ms", 25.0, "frame interval ms for long streams")
	longPromptBytes := fs.Int("long-prompt-bytes", 256, "approximate prompt bytes for long streams")
	longPattern := fs.String("long-pattern", "smooth", "long stream completion pattern: smooth or burst")
	longStallSpec := fs.String("long-stall-spec", "", "optional synthetic mock stall frameIdx:stallMs for testing")

	shortRate := fs.Int("short-rate", 0, "scheduled short requests per second (0=long-only control)")
	shortStagesRaw := fs.String("short-stages", "", "optional segmented stages name:rate:sec,name:rate:sec")
	shortFrames := fs.Int("short-frames", 0, "short request frames (0=JSON, 1..4=short stream)")
	shortTTFTMs := fs.Float64("short-ttft-ms", 10.0, "mock TTFT/latency ms for short requests")
	shortIntervalMs := fs.Float64("short-frame-interval-ms", 0.0, "frame interval ms for short streams")
	shortPromptBytes := fs.Int("short-prompt-bytes", 1024, "prompt bytes for short requests")
	shortLimit := fs.Int("short-limit", 1024, "drop short arrivals at this in-flight bound")
	shortSLOMs := fs.Int("short-slo-ms", 250, "goodput SLO budget in ms")
	shortTimeoutMs := fs.Int("short-timeout-ms", 15000, "client timeout ms for short requests")
	shortWarmSec := fs.Float64("short-warm-sec", 0.0, "optional short request warm-up seconds before T0")
	allowShortUpstreamStream := fs.Bool("allow-short-upstream-stream", false, "allow upstream stream=true on short JSON requests (used by Nimbus admission)")

	if err := fs.Parse(args); err != nil {
		return err
	}
	proto, err := normalizeProtocol(*protocolRaw)
	if err != nil {
		return err
	}
	longPayloadTmpl, err := loadPayloadTemplate(*longPayloadTemplatePath)
	if err != nil {
		return err
	}
	shortPayloadTmpl, err := loadPayloadTemplate(*shortPayloadTemplatePath)
	if err != nil {
		return err
	}
	targetBases := parseTargetList(*targetURL, *targetURLsCSV)
	if len(targetBases) == 0 {
		return errors.New("--url or --urls is required")
	}
	for _, u := range targetBases {
		if err := validateLoopbackOrigin(u); err != nil {
			return err
		}
	}
	if *longConc < 0 || *longFrames < 1 || *longTTFTMs < 0 || *longIntervalMs < 0 || *longPromptBytes < 1 {
		return errors.New("invalid long stream parameters")
	}
	if *longPattern != "smooth" && *longPattern != "burst" {
		return fmt.Errorf("invalid --long-pattern %q (expected smooth or burst)", *longPattern)
	}
	if *shortFrames < 0 || *shortFrames > 4 || *shortTTFTMs < 0 || *shortIntervalMs < 0 || *shortPromptBytes < 64 || *shortPromptBytes > 1048576 || *shortLimit < 1 || *shortSLOMs < 1 || *shortTimeoutMs < 1 || *shortWarmSec < 0 {
		return errors.New("invalid short request parameters")
	}
	if *rampSec < 0 || *durationSec <= 0 || *drainTimeoutSec < 0 {
		return errors.New("invalid timing parameters")
	}
	stages, stagesDurSec, err := parseShortStages(*shortStagesRaw, *shortRate, *durationSec)
	if err != nil {
		return err
	}
	effectiveDurSec := *durationSec
	if strings.TrimSpace(*shortStagesRaw) != "" {
		effectiveDurSec = stagesDurSec
	}
	totalShortPlanned := 0
	for _, stg := range stages {
		totalShortPlanned += stg.Planned
	}
	if totalShortPlanned > 2_000_000 {
		return errors.New("short planned requests exceed 2,000,000 cap")
	}
	if *longConc == 0 && totalShortPlanned == 0 {
		return errors.New("mixed requires long-concurrency > 0 or short planned requests > 0")
	}
	if *prefix != "" && (!isValidBenchID(*prefix) || len(*prefix) > 32) {
		return errors.New("--prefix must be 1..32 visible ASCII characters")
	}
	idPrefix := *prefix
	if idPrefix == "" {
		idPrefix = fmt.Sprintf("m%s", strconv.FormatInt(time.Now().UnixNano()%1_000_000_000, 36))
	}

	sharedKeys, err := readKeysFile(*keysFile)
	if err != nil {
		return err
	}
	longKeys := sharedKeys
	if *longKeysFile != "" {
		longKeys, err = readKeysFile(*longKeysFile)
		if err != nil {
			return err
		}
	}
	shortKeys := sharedKeys
	if *shortKeysFile != "" {
		shortKeys, err = readKeysFile(*shortKeysFile)
		if err != nil {
			return err
		}
	}
	if len(shortKeys) == 0 {
		shortKeys = []string{""}
	}

	// Strictly separate HTTP clients / connection pools for long, short, and control traffic.
	longClient := &http.Client{
		Transport: &http.Transport{
			Proxy: nil, MaxIdleConns: max(256, *longConc*2+64), MaxIdleConnsPerHost: max(256, *longConc*2+64),
			IdleConnTimeout: 120 * time.Second, ResponseHeaderTimeout: 30 * time.Second,
			DisableCompression: true, ForceAttemptHTTP2: false,
			DialContext: (&net.Dialer{Timeout: 15 * time.Second, KeepAlive: 60 * time.Second}).DialContext,
		},
	}
	defer longClient.CloseIdleConnections()

	shortClient := &http.Client{
		Transport: &http.Transport{
			Proxy: nil, MaxIdleConns: *shortLimit * len(targetBases), MaxIdleConnsPerHost: *shortLimit,
			IdleConnTimeout: 120 * time.Second, DisableCompression: true, ForceAttemptHTTP2: false,
			DialContext: (&net.Dialer{Timeout: 15 * time.Second, KeepAlive: 60 * time.Second}).DialContext,
		},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	defer shortClient.CloseIdleConnections()

	ctrl := &http.Client{
		Timeout:   15 * time.Second,
		Transport: &http.Transport{Proxy: nil, DisableCompression: true, ForceAttemptHTTP2: false},
	}
	defer ctrl.CloseIdleConnections()

	mockBase := strings.TrimRight(*mockURL, "/")
	telBases := parseTargetList(*telemetryURL, *telemetryURLsCSV)

	// Single coordinator performs ONE pre-trial mock reset before any load starts.
	if mockBase != "" {
		if err := doJSON(ctrl, http.MethodPost, mockBase+"/__mock__/reset", nil); err != nil {
			if err := doJSON(ctrl, http.MethodPost, mockBase+"/__mock__/drain", &mockDrainResponse{}); err != nil {
				return fmt.Errorf("pre-reset mock: %w", err)
			}
		}
	}

	effectiveDrain := *drainTimeoutSec
	if effectiveDrain <= 0 {
		longNomSec := (*longTTFTMs + float64(max(0, *longFrames-1))*(*longIntervalMs)) / 1000.0
		effectiveDrain = math.Max(15.0, 3.0*longNomSec+10.0)
	}

	fanoutTel := func(method, suffix string) (map[string]json.RawMessage, float64, error) {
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
				if err := doJSON(ctrl, method, u+suffix, &raws[i]); err != nil {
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
	measureDur := time.Duration(effectiveDurSec * float64(time.Second))
	drainDur := time.Duration(effectiveDrain * float64(time.Second))

	var telResetErr, telSnapErr error
	var resetTelByWorker map[string]json.RawMessage
	var resetSkewMs float64
	if len(telBases) > 0 && rampDur == 0 {
		resetTelByWorker, resetSkewMs, telResetErr = fanoutTel(http.MethodPost, "/__bench__/reset")
	}

	tStart := time.Now()
	tMeasureStart := tStart.Add(rampDur)
	tMeasureEnd := tMeasureStart.Add(measureDur)
	stopNewCtx, stopNewCancel := context.WithDeadline(context.Background(), tMeasureEnd)
	defer stopNewCancel()
	drainCtx, drainCancel := context.WithDeadline(context.Background(), tMeasureEnd.Add(drainDur))
	defer drainCancel()

	epPath := endpointPathForProtocol(proto)
	endpoints := make([]string, len(targetBases))
	for i, base := range targetBases {
		endpoints[i] = base + epPath
	}

	// Independent long-stream state
	longPrefix := idPrefix + "-L"
	longPadding := buildPromptPadding(*longPromptBytes)
	longPairer := newTTFTPairer()
	var longITLHist, longPerStreamMaxStallHist latencyHistogram
	var longStarted, longCompleted, longWithFirst, longHTTPErrs, longNetErrs, longCorrupt, longDrainTO, longErrCnt atomic.Int64
	var longWinStarted, longWinCompleted, longWinCompletionsInWin, longWinErrCnt atomic.Int64
	var longPolicyRejects, longResourceErrs atomic.Int64
	var longActive, longWaiting, longWinFrames, longMiss, longDup, longOOO, longTrunc, longReadErrs atomic.Int64
	var longMissingUsage, longUsageMismatch, longTrailingAfterDone, longBlockProtoErrs, longStopReasonMismatch, longSpliced atomic.Int64
	var longWireSSEEvents, longWireBytes, longReqBytesSum, longReqBytesCount, longReqBytesMax atomic.Int64
	var longActiveStreamNs, longMaxStallUs, longMaxSilenceUs atomic.Int64
	var longMapMu sync.Mutex
	longStatusCounts := make(map[string]int64)
	longErrorReasons := make(map[string]int64)
	longPerWorker := make(map[int]*workerLoadSummary, len(endpoints))
	longPerWorkerAccs := make(map[int]map[int]struct{}, len(endpoints))
	var longRecsMu sync.Mutex
	longRecords := make([]streamRecord, 0, 256)
	slotTrackers := make([]mixedSlotTracker, *longConc)

	updateMaxAtomic := func(dst *atomic.Int64, v int64) {
		if v <= 0 {
			return
		}
		for {
			cur := dst.Load()
			if v <= cur || dst.CompareAndSwap(cur, v) {
				return
			}
		}
	}
	recordLongErr := func(bucket *atomic.Int64, reqInWin bool, status, reason string) {
		bucket.Add(1)
		longErrCnt.Add(1)
		if reqInWin {
			longWinErrCnt.Add(1)
		}
		longMapMu.Lock()
		if status != "" {
			longStatusCounts[status]++
		}
		if reason != "" {
			longErrorReasons[reason]++
		}
		longMapMu.Unlock()
	}

	// Independent short-request state
	shortPrefix := idPrefix + "-S"
	shortWarmPrefix := idPrefix + "-SW"
	shortPadding := strings.Repeat("bench text ", (*shortPromptBytes)/11+1)
	shortRows := make([]arrival, totalShortPlanned)
	var shortWarmRows []arrival
	var shortWarmMu sync.Mutex
	var shortActive atomic.Int64
	var shortSchedCnt, shortSentCnt, shortOKCnt, shortDropCnt, shortLateCutoffCnt, shortDrainTOCnt, shortErrCnt, shortPolicyCnt, shortResErrCnt atomic.Int64

	// Single coordinator telemetry barrier
	var windowTel json.RawMessage
	var windowTelByWorker map[string]json.RawMessage
	var barrierSkewMs float64
	var actualMeasureDurNs atomic.Int64
	var bgWG sync.WaitGroup
	if len(telBases) > 0 {
		bgWG.Add(1)
		go func() {
			defer bgWG.Done()
			if rampDur > 0 {
				time.Sleep(time.Until(tMeasureStart))
				resetTelByWorker, resetSkewMs, telResetErr = fanoutTel(http.MethodPost, "/__bench__/reset")
			}
			time.Sleep(time.Until(tMeasureEnd))
			actualMeasureDurNs.Store(time.Since(tMeasureStart).Nanoseconds())
			windowTelByWorker, barrierSkewMs, telSnapErr = fanoutTel(http.MethodGet, "/__bench__/telemetry")
			if len(telBases) == 1 {
				windowTel = windowTelByWorker["w0"]
			}
		}()
	}

	// Single coordinator non-destructive Mock event poller
	var mockEventsMu sync.Mutex
	var collectedMockEvents []mockAttemptEvent
	var mockCursor int64
	var mockDroppedEvents atomic.Int64
	pollMockOnce := func() error {
		if mockBase == "" {
			return nil
		}
		var evResp mockEventsResponse
		if err := doJSON(ctrl, http.MethodGet, fmt.Sprintf("%s/__mock__/events?after=%d", mockBase, mockCursor), &evResp); err != nil {
			return err
		}
		mockCursor = evResp.NextCursor
		updateMaxAtomic(&mockDroppedEvents, evResp.DroppedEvents)
		if len(evResp.Events) > 0 {
			longBatch := make([]mockAttemptEvent, 0, len(evResp.Events))
			for _, ev := range evResp.Events {
				if strings.HasPrefix(ev.BenchID, longPrefix+"-") {
					longBatch = append(longBatch, ev)
				}
			}
			if len(longBatch) > 0 {
				longPairer.MergeEvents(longBatch, evResp.DroppedEvents)
			}
			mockEventsMu.Lock()
			collectedMockEvents = append(collectedMockEvents, evResp.Events...)
			mockEventsMu.Unlock()
		}
		return nil
	}

	pairStop := make(chan struct{})
	if mockBase != "" {
		bgWG.Add(1)
		go func() {
			defer bgWG.Done()
			ticker := time.NewTicker(1 * time.Second)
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

	stageNameAtUs := func(us int64) string {
		for _, stg := range stages {
			if us >= stg.StartUs && us < stg.EndUs {
				return stg.Name
			}
		}
		if len(stages) > 0 {
			return stages[len(stages)-1].Name
		}
		return "steady"
	}

	// Unified 100ms sampler + co-window timeline (cut at every 1s tick AND every stage boundary!)
	var sumA, sumW, sampleCnt, peakActive, peakWaiting, peakLongCompPerSec int64
	var timelinePoints []mixedTimelinePoint
	bgWG.Add(1)
	go func() {
		defer bgWG.Done()
		ticker := time.NewTicker(100 * time.Millisecond)
		defer ticker.Stop()
		var prevBucketUs int64
		var prevLongComp, prevShortSent, prevShortOK, prevShortDrop, prevShortLateCut, prevShortErr int64
		var secMaxSilUs int64
		measureWinUs := tMeasureEnd.Sub(tMeasureStart).Microseconds()

		// Build sorted, deduplicated cutpoints covering both 1s ticks and exact stage boundaries.
		cutSet := make(map[int64]struct{})
		for secUs := int64(1_000_000); secUs < measureWinUs; secUs += 1_000_000 {
			cutSet[secUs] = struct{}{}
		}
		for _, stg := range stages {
			if stg.EndUs > 0 && stg.EndUs < measureWinUs {
				cutSet[stg.EndUs] = struct{}{}
			}
		}
		if measureWinUs > 0 {
			cutSet[measureWinUs] = struct{}{}
		}
		cutPointsUs := make([]int64, 0, len(cutSet))
		for c := range cutSet {
			cutPointsUs = append(cutPointsUs, c)
		}
		sort.Slice(cutPointsUs, func(i, j int) bool { return cutPointsUs[i] < cutPointsUs[j] })
		nextCutIdx := 0

		sampleLiveSilence := func(now time.Time) {
			nowNs := now.UnixNano()
			t0Ns := tMeasureStart.UnixNano()
			for i := range slotTrackers {
				if slotTrackers[i].active.Load() {
					lastNs := slotTrackers[i].lastFrameUnixNs.Load()
					if lastNs > 0 {
						baseNs := lastNs
						if baseNs < t0Ns {
							baseNs = t0Ns
						}
						if silUs := (nowNs - baseNs) / 1000; silUs > 0 {
							updateMaxAtomic(&longMaxSilenceUs, silUs)
							slotTrackers[i].updateSilenceUs(silUs)
							if silUs > secMaxSilUs {
								secMaxSilUs = silUs
							}
						}
					}
				}
			}
		}

		emitBucket := func(curElapsedUs int64) {
			if curElapsedUs <= prevBucketUs {
				return
			}
			if curElapsedUs > measureWinUs {
				curElapsedUs = measureWinUs
			}
			midUs := (prevBucketUs + curElapsedUs) / 2
			curComp := longWinCompletionsInWin.Load()
			compDelta := curComp - prevLongComp
			prevLongComp = curComp
			if compDelta > peakLongCompPerSec {
				peakLongCompPerSec = compDelta
			}
			curSent := shortSentCnt.Load()
			curOK := shortOKCnt.Load()
			curDrop := shortDropCnt.Load()
			curLateCut := shortLateCutoffCnt.Load()
			curErr := shortErrCnt.Load()
			timelinePoints = append(timelinePoints, mixedTimelinePoint{
				bucketStartUs:      prevBucketUs,
				bucketEndUs:        curElapsedUs,
				BucketStartS:       round3(float64(prevBucketUs) / 1e6),
				ElapsedS:           round3(float64(curElapsedUs) / 1e6),
				ShortStage:         stageNameAtUs(midUs),
				LongActiveStreams:  longActive.Load(),
				LongWaitingTTFT:    longWaiting.Load(),
				LongWindowFrames:   longWinFrames.Load(),
				LongCompletions:    curComp,
				LongCompletionsSec: compDelta,
				LongErrors:         longWinErrCnt.Load(),
				LongMaxSilenceMs:   round3(float64(secMaxSilUs) / 1000.0),
				ShortScheduled:     shortSchedCnt.Load(),
				ShortSent:          curSent,
				ShortSentSec:       curSent - prevShortSent,
				ShortOK:            curOK,
				ShortOKSec:         curOK - prevShortOK,
				ShortDropped:       curDrop,
				ShortDroppedSec:    curDrop - prevShortDrop,
				ShortLateCutoff:    curLateCut,
				ShortLateCutoffSec: curLateCut - prevShortLateCut,
				ShortInFlight:      shortActive.Load(),
				ShortErrors:        curErr,
				ShortErrorsSec:     curErr - prevShortErr,
				ShortPolicyRejects: shortPolicyCnt.Load(),
				ShortResourceErrs:  shortResErrCnt.Load(),
			})
			prevShortSent = curSent
			prevShortOK = curOK
			prevShortDrop = curDrop
			prevShortLateCut = curLateCut
			prevShortErr = curErr
			secMaxSilUs = 0
			prevBucketUs = curElapsedUs
		}

		flushRemainingCuts := func() {
			for nextCutIdx < len(cutPointsUs) {
				emitBucket(cutPointsUs[nextCutIdx])
				nextCutIdx++
			}
			emitBucket(measureWinUs)
		}

		for {
			select {
			case now := <-ticker.C:
				if now.Before(tMeasureStart) {
					continue
				}
				if !now.Before(tMeasureEnd) {
					sampleLiveSilence(tMeasureEnd)
					flushRemainingCuts()
					actualMeasureDurNs.CompareAndSwap(0, now.Sub(tMeasureStart).Nanoseconds())
					return
				}
				sampleLiveSilence(now)
				a, w := longActive.Load(), longWaiting.Load()
				sumA, sumW, sampleCnt = sumA+a, sumW+w, sampleCnt+1
				peakActive, peakWaiting = max(peakActive, a), max(peakWaiting, w)
				elapsedUs := now.Sub(tMeasureStart).Microseconds()
				for nextCutIdx < len(cutPointsUs) && elapsedUs >= cutPointsUs[nextCutIdx] {
					emitBucket(cutPointsUs[nextCutIdx])
					nextCutIdx++
				}
			case <-stopNewCtx.Done():
				sampleLiveSilence(tMeasureEnd)
				flushRemainingCuts()
				return
			}
		}
	}()

	// Execute one long stream with independent client, plan tags, and complete silence tracking
	execOneLong := func(slotID, targetIdx, seq, accountIdx int, apiKey string) bool {
		benchID := fmt.Sprintf("%s-w%d-s%d", longPrefix, slotID, seq)
		tReqStart := time.Now()
		phase := "window"
		if tReqStart.Before(tMeasureStart) {
			phase = "ramp"
		} else if !tReqStart.Before(tMeasureEnd) {
			phase = "drain"
		}
		reqInWin := phase == "window"
		rec := streamRecord{
			ID:             benchID,
			Account:        accountIdx,
			WorkerIndex:    targetIdx,
			Phase:          phase,
			InWindowStart:  reqInWin,
			StartUs:        tReqStart.Sub(tMeasureStart).Microseconds(),
			FirstUs:        -1,
			ClientTTFTUs:   -1,
			ExpectedFrames: *longFrames,
		}
		var streamWinFrames int64
		defer func() {
			now := time.Now()
			rec.EndUs = now.Sub(tMeasureStart).Microseconds()
			rec.FinishUnixUs = now.UnixMicro()
			longMapMu.Lock()
			ws := longPerWorker[targetIdx]
			if ws == nil {
				ws = &workerLoadSummary{}
				longPerWorker[targetIdx] = ws
			}
			if rec.Result == "ok" {
				ws.StreamsCompleted++
			} else {
				ws.ErrorCount++
			}
			ws.WindowFrames += streamWinFrames
			longMapMu.Unlock()
			if *longRecordsFile != "" {
				longRecsMu.Lock()
				longRecords = append(longRecords, rec)
				longRecsMu.Unlock()
			}
		}()

		longStarted.Add(1)
		longMapMu.Lock()
		ws := longPerWorker[targetIdx]
		if ws == nil {
			ws = &workerLoadSummary{}
			longPerWorker[targetIdx] = ws
		}
		ws.RequestsStarted++
		accs := longPerWorkerAccs[targetIdx]
		if accs == nil {
			accs = make(map[int]struct{})
			longPerWorkerAccs[targetIdx] = accs
		}
		accs[accountIdx] = struct{}{}
		ws.UniqueAccounts = len(accs)
		longMapMu.Unlock()
		if reqInWin {
			longWinStarted.Add(1)
		}

		req, longReqBytes, err := newMixedLongRequest(
			drainCtx, endpoints[targetIdx], proto, apiKey, *model, benchID,
			*longFrames, *longTTFTMs, *longIntervalMs, longPadding, *longStallSpec, longPayloadTmpl,
		)
		if err != nil {
			reason := "build_err:" + compactString(err.Error(), 120)
			rec.Result = "build_err"
			rec.ErrorReason = reason
			longResourceErrs.Add(1)
			recordLongErr(&longNetErrs, reqInWin, "build_err", reason)
			return !sleepCtx(stopNewCtx, 25*time.Millisecond)
		}
		rec.RequestBytes = longReqBytes
		longReqBytesSum.Add(longReqBytes)
		longReqBytesCount.Add(1)
		updateMaxAtomic(&longReqBytesMax, longReqBytes)
		longWaiting.Add(1)
		resp, err := longClient.Do(req)
		if err != nil {
			longWaiting.Add(-1)
			if drainCtx.Err() != nil {
				rec.Result = "drain_timeout"
				rec.ErrorReason = "drain_timeout:headers"
				longResourceErrs.Add(1)
				recordLongErr(&longDrainTO, reqInWin, "drain_timeout", "drain_timeout:headers")
				return true
			}
			reason := "net_err:" + compactString(err.Error(), 120)
			rec.Result = "transport"
			if errors.Is(err, context.DeadlineExceeded) {
				rec.Result = "timeout"
			}
			rec.ErrorReason = reason
			longResourceErrs.Add(1)
			recordLongErr(&longNetErrs, reqInWin, "net_err", reason)
			return !sleepCtx(stopNewCtx, 25*time.Millisecond)
		}
		rec.Status = resp.StatusCode
		if resp.StatusCode != http.StatusOK {
			longWaiting.Add(-1)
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
			if resp.StatusCode == http.StatusUnauthorized || resp.StatusCode == http.StatusTooManyRequests {
				longPolicyRejects.Add(1)
			} else {
				longResourceErrs.Add(1)
			}
			recordLongErr(&longHTTPErrs, reqInWin, strconv.Itoa(resp.StatusCode), classified)
			return !sleepCtx(stopNewCtx, 25*time.Millisecond)
		}
		longMapMu.Lock()
		longStatusCounts["200"]++
		longMapMu.Unlock()

		tracker := &slotTrackers[slotID]
		tracker.streamMaxSilUs.Store(0)
		sawFirst, expectedNext, framesSeen := false, 0, 0
		var sMiss, sDup, sOOO int64
		var firstContentTime, prevTime time.Time
		var streamMaxGapUs int64
		sourceSet := make(map[string]struct{}, 2)
		sawUntagged := false
		sseOut := readProtocolSSE(resp.Body, proto, 0, true, func(idx int, src string) bool {
			if src != "" {
				sourceSet[src] = struct{}{}
			} else {
				sawUntagged = true
			}
			now := time.Now()
			inWin := !now.Before(tMeasureStart) && now.Before(tMeasureEnd)
			isValidNewFrame := false
			switch {
			case idx == expectedNext:
				expectedNext++
				isValidNewFrame = true
			case idx > expectedNext:
				d := int64(idx - expectedNext)
				longMiss.Add(d)
				sMiss += d
				expectedNext = idx + 1
				isValidNewFrame = true
			case idx == expectedNext-1:
				longDup.Add(1)
				sDup++
			default:
				longOOO.Add(1)
				sOOO++
			}
			if !sawFirst {
				sawFirst = true
				firstContentTime = now
				longWaiting.Add(-1)
				longActive.Add(1)
				longWithFirst.Add(1)
				tracker.lastFrameUnixNs.Store(now.UnixNano())
				tracker.active.Store(true)
				ttftUs := now.Sub(tReqStart).Microseconds()
				rec.FirstUs = now.Sub(tMeasureStart).Microseconds()
				rec.ClientTTFTUs = ttftUs
				longPairer.RecordClient(benchID, ttftUs, reqInWin)
			} else if isValidNewFrame {
				tracker.lastFrameUnixNs.Store(now.UnixNano())
				if inWin {
					gapUs := now.Sub(prevTime).Microseconds()
					longITLHist.Record(float64(gapUs) / 1000.0)
					updateMaxAtomic(&longMaxStallUs, gapUs)
					updateMaxAtomic(&longMaxSilenceUs, gapUs)
					if gapUs > streamMaxGapUs {
						streamMaxGapUs = gapUs
					}
				} else if prevTime.Before(tMeasureEnd) && now.After(tMeasureStart) {
					// Capture any silence interval intersecting [T0, T1) even if the frame arrives after T1!
					sStart := prevTime
					if sStart.Before(tMeasureStart) {
						sStart = tMeasureStart
					}
					sEnd := now
					if sEnd.After(tMeasureEnd) {
						sEnd = tMeasureEnd
					}
					if sEnd.After(sStart) {
						silUs := sEnd.Sub(sStart).Microseconds()
						updateMaxAtomic(&longMaxSilenceUs, silUs)
						updateMaxAtomic(&longMaxStallUs, silUs)
						if silUs > streamMaxGapUs {
							streamMaxGapUs = silUs
						}
					}
				}
			}
			if isValidNewFrame {
				framesSeen++
				if inWin {
					longWinFrames.Add(1)
					streamWinFrames++
				}
				prevTime = now
			}
			return true
		})
		sawDone, sawUsage, trailingAfterDone := sseOut.SawDone, sseOut.SawUsage, sseOut.TrailingAfterDone
		promptTok, compTok, readErr := sseOut.PromptTokens, sseOut.CompletionTokens, sseOut.ReadErr
		longWireSSEEvents.Add(sseOut.WireEvents)
		longWireBytes.Add(sseOut.WireBytes)
		if sseOut.BlockProtocolErrors > 0 {
			longBlockProtoErrs.Add(sseOut.BlockProtocolErrors)
		}
		streamEndTime := time.Now()
		tracker.active.Store(false)
		_ = resp.Body.Close()

		if sawFirst {
			longActive.Add(-1)
			overlapStart := firstContentTime
			if overlapStart.Before(tMeasureStart) {
				overlapStart = tMeasureStart
			}
			overlapEnd := streamEndTime
			if overlapEnd.After(tMeasureEnd) {
				overlapEnd = tMeasureEnd
			}
			if overlapEnd.After(overlapStart) {
				longActiveStreamNs.Add(overlapEnd.Sub(overlapStart).Nanoseconds())
			}
			// Always check trailing silence between last content frame and stream end (within [T0, T1)).
			if !prevTime.IsZero() && prevTime.Before(tMeasureEnd) && streamEndTime.After(tMeasureStart) {
				sStart := prevTime
				if sStart.Before(tMeasureStart) {
					sStart = tMeasureStart
				}
				sEnd := streamEndTime
				if sEnd.After(tMeasureEnd) {
					sEnd = tMeasureEnd
				}
				if sEnd.After(sStart) {
					endSilence := sEnd.Sub(sStart).Microseconds()
					updateMaxAtomic(&longMaxSilenceUs, endSilence)
					if endSilence > streamMaxGapUs {
						streamMaxGapUs = endSilence
					}
					if !sawDone || expectedNext != *longFrames || endSilence > int64(*longIntervalMs*1000.0*2.0) {
						updateMaxAtomic(&longMaxStallUs, endSilence)
					}
				}
			}
			if liveSil := tracker.streamMaxSilUs.Load(); liveSil > streamMaxGapUs {
				streamMaxGapUs = liveSil
			}
			if streamMaxGapUs > 0 && overlapEnd.After(overlapStart) {
				longPerStreamMaxStallHist.Record(float64(streamMaxGapUs) / 1000.0)
			}
		} else {
			longWaiting.Add(-1)
		}

		rec.FramesSeen = framesSeen
		rec.SawDone = sawDone
		rec.SawUsage = sawUsage
		rec.UsagePrompt = promptTok
		rec.UsageCompletion = compTok
		rec.MissingFrames = sMiss
		rec.DupFrames = sDup
		rec.OOOFrames = sOOO
		rec.WireSSEEvents = sseOut.WireEvents
		rec.WireBytes = sseOut.WireBytes
		rec.StopReason = sseOut.StopReason
		rec.BlockProtocolErrors = sseOut.BlockProtocolErrors
		if len(sourceSet) > 0 {
			tags := make([]string, 0, len(sourceSet))
			for k := range sourceSet {
				tags = append(tags, k)
			}
			sort.Strings(tags)
			rec.SourceTags = tags
			if len(tags) == 1 && !sawUntagged {
				rec.WinnerSource = tags[0]
			} else {
				rec.Spliced = true
			}
		}

		switch {
		case drainCtx.Err() != nil && (readErr != nil || !sawDone || expectedNext != *longFrames):
			rec.Result = "drain_timeout"
			rec.ErrorReason = "drain_timeout:stream"
			longResourceErrs.Add(1)
			recordLongErr(&longDrainTO, reqInWin, "drain_timeout", "drain_timeout:stream")
			return true
		case readErr != nil:
			reason := "stream_err:" + compactString(readErr.Error(), 120)
			rec.Result = "read"
			rec.ErrorReason = reason
			longReadErrs.Add(1)
			longResourceErrs.Add(1)
			recordLongErr(&longCorrupt, reqInWin, "stream_err", reason)
		case rec.Spliced:
			reason := "spliced_stream:sources=" + strings.Join(rec.SourceTags, ",")
			rec.Result = "corrupt"
			rec.ErrorReason = reason
			longSpliced.Add(1)
			longResourceErrs.Add(1)
			recordLongErr(&longCorrupt, reqInWin, "spliced_stream", reason)
		case !sawDone || expectedNext != *longFrames:
			reason := fmt.Sprintf("truncated:saw_done=%t,frames=%d/%d", sawDone, expectedNext, *longFrames)
			rec.Result = "truncated"
			rec.ErrorReason = reason
			longTrunc.Add(1)
			longResourceErrs.Add(1)
			recordLongErr(&longCorrupt, reqInWin, "", reason)
		case sMiss > 0 || sDup > 0 || sOOO > 0:
			reason := fmt.Sprintf("corrupt:missing=%d,dup=%d,ooo=%d", sMiss, sDup, sOOO)
			rec.Result = "corrupt"
			rec.ErrorReason = reason
			longResourceErrs.Add(1)
			recordLongErr(&longCorrupt, reqInWin, "", reason)
		case sseOut.BlockProtocolErrors > 0:
			reason := fmt.Sprintf("protocol_block_error:count=%d", sseOut.BlockProtocolErrors)
			rec.Result = "corrupt"
			rec.ErrorReason = reason
			longResourceErrs.Add(1)
			recordLongErr(&longCorrupt, reqInWin, "protocol_block_error", reason)
		case trailingAfterDone:
			rec.Result = "corrupt"
			rec.ErrorReason = "trailing_data_after_done"
			longTrailingAfterDone.Add(1)
			longResourceErrs.Add(1)
			recordLongErr(&longCorrupt, reqInWin, "trailing_after_done", "trailing_data_after_done")
		case sseOut.StopReason != expectedStopReason(proto):
			reason := fmt.Sprintf("stop_reason_mismatch:got=%q,expected=%q", sseOut.StopReason, expectedStopReason(proto))
			rec.Result = "stop_reason_mismatch"
			rec.ErrorReason = reason
			longStopReasonMismatch.Add(1)
			longResourceErrs.Add(1)
			recordLongErr(&longCorrupt, reqInWin, "stop_reason_mismatch", reason)
		case *requireUsage && !sawUsage:
			rec.Result = "missing_usage"
			rec.ErrorReason = "missing_usage"
			longMissingUsage.Add(1)
			recordLongErr(&longCorrupt, reqInWin, "missing_usage", "missing_usage")
		case *requireUsage && (promptTok <= 0 || (*expectedPromptTokens > 0 && promptTok != *expectedPromptTokens) || compTok != *longFrames):
			reason := fmt.Sprintf("usage_mismatch:prompt=%d,expected_prompt=%d,completion=%d,expected_frames=%d", promptTok, *expectedPromptTokens, compTok, *longFrames)
			rec.Result = "usage_mismatch"
			rec.ErrorReason = reason
			longUsageMismatch.Add(1)
			recordLongErr(&longCorrupt, reqInWin, "usage_mismatch", reason)
		default:
			rec.Result = "ok"
			longCompleted.Add(1)
			if reqInWin {
				longWinCompleted.Add(1)
			}
			if !streamEndTime.Before(tMeasureStart) && streamEndTime.Before(tMeasureEnd) {
				longWinCompletionsInWin.Add(1)
			}
		}
		return false
	}

	// Execute one short request with independent client, drainCtx deadline, and response plan tags
	execOneShort := func(a *arrival, originBase, apiKey string, isSteady bool) {
		dispUs := time.Since(tMeasureStart).Microseconds()
		if isSteady && dispUs <= 0 {
			dispUs = 1
		}
		a.Dispatch = dispUs
		reqCtx, reqCancel := context.WithTimeout(drainCtx, time.Duration(*shortTimeoutMs)*time.Millisecond)
		defer reqCancel()
		req, shortReqBytes, err := newMixedShortRequest(
			reqCtx, originBase+epPath, proto, apiKey, *model, a.ID,
			*shortFrames, *shortTTFTMs, *shortIntervalMs, *shortPromptBytes, shortPadding, shortPayloadTmpl,
		)
		if err != nil {
			a.Result = "invalid_request"
			if isSteady {
				shortErrCnt.Add(1)
				shortResErrCnt.Add(1)
			}
			return
		}
		a.RequestBytes = shortReqBytes
		var sent atomic.Int64
		trace := &httptrace.ClientTrace{WroteRequest: func(info httptrace.WroteRequestInfo) {
			if info.Err == nil {
				sUs := time.Since(tMeasureStart).Microseconds()
				if isSteady && sUs <= 0 {
					sUs = 1
				}
				sent.CompareAndSwap(0, sUs)
			}
		}}
		resp, err := shortClient.Do(req.WithContext(httptrace.WithClientTrace(req.Context(), trace)))
		defer func() {
			a.End = time.Since(tMeasureStart).Microseconds()
			a.Finish = time.Now().UnixMicro()
			a.Sent = sent.Load()
			if isSteady && a.Sent != 0 {
				shortSentCnt.Add(1)
			}
		}()
		if err != nil {
			if drainCtx.Err() != nil {
				a.Result = "drain_timeout"
				if isSteady {
					shortDrainTOCnt.Add(1)
					shortErrCnt.Add(1)
					shortResErrCnt.Add(1)
				}
				return
			}
			a.Result = "transport"
			if errors.Is(err, context.DeadlineExceeded) {
				a.Result = "timeout"
			}
			if isSteady {
				shortErrCnt.Add(1)
				shortResErrCnt.Add(1)
			}
			return
		}
		defer resp.Body.Close()
		a.Status = resp.StatusCode
		if a.Status != http.StatusOK {
			data, rerr := io.ReadAll(io.LimitReader(resp.Body, 4096))
			_, _ = io.Copy(io.Discard, resp.Body)
			if isSteady {
				shortErrCnt.Add(1)
				if a.Status == http.StatusUnauthorized || a.Status == http.StatusTooManyRequests {
					shortPolicyCnt.Add(1)
				} else {
					shortResErrCnt.Add(1)
				}
			}
			if rerr != nil {
				if drainCtx.Err() != nil {
					a.Result = "drain_timeout"
					if isSteady {
						shortDrainTOCnt.Add(1)
					}
					return
				}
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
		if *shortFrames > 0 {
			expectedNext := 0
			framesSeen := 0
			var sMiss, sDup, sOOO int64
			sawFirst := false
			sourceSet := make(map[string]struct{}, 2)
			sawUntagged := false
			sseOut := readProtocolSSE(resp.Body, proto, 0, true, func(idx int, src string) bool {
				if src != "" {
					sourceSet[src] = struct{}{}
				} else {
					sawUntagged = true
				}
				if !sawFirst {
					sawFirst = true
					a.FirstContent = time.Since(tMeasureStart).Microseconds()
				}
				switch {
				case idx == expectedNext:
					expectedNext++
					framesSeen++
				case idx > expectedNext:
					sMiss += int64(idx - expectedNext)
					expectedNext = idx + 1
					framesSeen++
				case idx == expectedNext-1:
					sDup++
				default:
					sOOO++
				}
				return true
			})
			done, sawUsage, trailingAfterDone := sseOut.SawDone, sseOut.SawUsage, sseOut.TrailingAfterDone
			pTok, cTok, rerr := sseOut.PromptTokens, sseOut.CompletionTokens, sseOut.ReadErr
			a.FramesSeen = framesSeen
			a.SawDone = done
			a.SawUsage = sawUsage
			a.WireSSEEvents = sseOut.WireEvents
			a.WireBytes = sseOut.WireBytes
			a.StopReason = sseOut.StopReason
			if sawUsage {
				a.UsagePrompt = pTok
				a.UsageCompletion = cTok
			}
			if len(sourceSet) > 0 {
				tags := make([]string, 0, len(sourceSet))
				for k := range sourceSet {
					tags = append(tags, k)
				}
				sort.Strings(tags)
				a.SourceTags = tags
				if len(tags) == 1 && !sawUntagged {
					a.WinnerSource = tags[0]
				} else {
					a.Spliced = true
				}
			}
			if rerr != nil || (drainCtx.Err() != nil && (!done || framesSeen != *shortFrames || expectedNext != *shortFrames)) {
				if drainCtx.Err() != nil {
					a.Result = "drain_timeout"
					if isSteady {
						shortDrainTOCnt.Add(1)
						shortErrCnt.Add(1)
						shortResErrCnt.Add(1)
					}
					return
				}
				a.Result = "read"
				if errors.Is(rerr, context.DeadlineExceeded) {
					a.Result = "timeout"
				}
				if isSteady {
					shortErrCnt.Add(1)
					shortResErrCnt.Add(1)
				}
				return
			}
			if a.Spliced {
				a.Result = "corrupt"
				if isSteady {
					shortErrCnt.Add(1)
					shortResErrCnt.Add(1)
				}
				return
			}
			if !done || trailingAfterDone || sseOut.BlockProtocolErrors > 0 || sseOut.StopReason != expectedStopReason(proto) || framesSeen != *shortFrames || expectedNext != *shortFrames || sMiss > 0 || sDup > 0 || sOOO > 0 {
				if isSteady {
					shortErrCnt.Add(1)
					shortResErrCnt.Add(1)
				}
				return
			}
			if *requireUsage && (!sawUsage || pTok != *expectedPromptTokens || cTok != *shortFrames) {
				if isSteady {
					shortErrCnt.Add(1)
					shortResErrCnt.Add(1)
				}
				return
			}
		} else {
			data, rerr := io.ReadAll(resp.Body)
			if rerr != nil {
				if drainCtx.Err() != nil {
					a.Result = "drain_timeout"
					if isSteady {
						shortDrainTOCnt.Add(1)
						shortErrCnt.Add(1)
						shortResErrCnt.Add(1)
					}
					return
				}
				a.Result = "read"
				if errors.Is(rerr, context.DeadlineExceeded) {
					a.Result = "timeout"
				}
				if isSteady {
					shortErrCnt.Add(1)
					shortResErrCnt.Add(1)
				}
				return
			}
			a.WireBytes = int64(len(data))
			a.FirstContent = time.Since(tMeasureStart).Microseconds()
			okBody, sawUsage, pTok, cTok, frameSrc := parseNonStreamProtocolResponse(data, proto, *requireUsage, *expectedPromptTokens, true)
			if sawUsage {
				a.SawUsage = true
				a.UsagePrompt = pTok
				a.UsageCompletion = cTok
			}
			if frameSrc != "" {
				a.WinnerSource = frameSrc
				a.SourceTags = []string{frameSrc}
			}
			if !okBody {
				if isSteady {
					shortErrCnt.Add(1)
					shortResErrCnt.Add(1)
				}
				return
			}
		}
		a.Result = "ok"
		if isSteady {
			shortOKCnt.Add(1)
		}
	}

	// Launch long-stream goroutines (if longConcurrency > 0)
	var longWG sync.WaitGroup
	if *longConc > 0 {
		nominalLongSec := (*longTTFTMs + float64(max(0, *longFrames-1))*(*longIntervalMs)) / 1000.0
		var burstMu sync.Mutex
		burstWave := 1
		burstArrived := 0
		burstCh := make(chan struct{})
		waitBurstBarrier := func(nextWave int) bool {
			if *longConc <= 1 {
				return stopNewCtx.Err() == nil
			}
			burstMu.Lock()
			if nextWave > burstWave {
				burstWave = nextWave
				burstArrived = 0
				burstCh = make(chan struct{})
			}
			ch := burstCh
			burstArrived++
			if burstArrived >= *longConc {
				close(ch)
				burstMu.Unlock()
				return stopNewCtx.Err() == nil
			}
			burstMu.Unlock()
			select {
			case <-ch:
				return stopNewCtx.Err() == nil
			case <-stopNewCtx.Done():
				return false
			}
		}

		for slot := 0; slot < *longConc; slot++ {
			longWG.Add(1)
			go func(slotID int) {
				defer longWG.Done()
				if *longPattern == "smooth" {
					if rampDur > 0 && *longConc > 1 {
						staggerDur := rampDur
						if nominalLongSec > 0 && time.Duration(nominalLongSec*float64(time.Second)) < staggerDur {
							staggerDur = time.Duration(nominalLongSec * float64(time.Second))
						}
						delay := time.Duration(int64(slotID) * int64(staggerDur) / int64(*longConc))
						if !sleepCtx(stopNewCtx, delay) {
							return
						}
					}
				} else {
					// Burst pattern: align all C slots to start together so cohort completions
					// cluster inside [T0, T1) while keeping total stream parameters identical.
					burstOffset := rampDur - time.Duration(0.5*nominalLongSec*float64(time.Second))
					if burstOffset < 0 {
						burstOffset = 0
					}
					if burstOffset > 0 && !sleepCtx(stopNewCtx, burstOffset) {
						return
					}
				}
				localIdx := 0
				accountIdx := *longAccountBase
				var key string
				if len(longKeys) > 0 {
					localIdx = slotID % len(longKeys)
					accountIdx = *longAccountBase + localIdx
					key = longKeys[localIdx]
				}
				for seq := 1; time.Now().Before(tMeasureEnd); seq++ {
					targetIdx := targetWorkerIndexForStream(slotID, seq, len(endpoints), len(longKeys))
					if execOneLong(slotID, targetIdx, seq, accountIdx, key) {
						return
					}
					if *longPattern == "burst" && time.Now().Before(tMeasureEnd) {
						if !waitBurstBarrier(seq + 1) {
							return
						}
					}
				}
			}(slot)
		}
	}

	// Launch short-request open-loop scheduler on the SAME single monotonic clock [T0, T1)
	var shortWG sync.WaitGroup
	if totalShortPlanned > 0 {
		shortWG.Add(1)
		go func() {
			defer shortWG.Done()
			// Optional pre-T0 short warm-up
			if *shortWarmSec > 0 && stages[0].Rate > 0 {
				warmRate := stages[0].Rate
				warmDur := time.Duration(*shortWarmSec * float64(time.Second))
				if warmDur > rampDur {
					warmDur = rampDur
				}
				warmCount := int(math.Round(float64(warmRate) * warmDur.Seconds()))
				warmStart := tMeasureStart.Add(-warmDur)
				if warmCount > 0 {
					shortWarmMu.Lock()
					shortWarmRows = make([]arrival, warmCount)
					shortWarmMu.Unlock()
					for i := 0; i < warmCount; i++ {
						planTime := warmStart.Add(time.Duration(int64(i)*1_000_000/int64(warmRate)) * time.Microsecond)
						if !planTime.Before(tMeasureStart) {
							break
						}
						time.Sleep(time.Until(planTime))
						if !time.Now().Before(tMeasureStart) {
							break
						}
						a := &shortWarmRows[i]
						a.ID = fmt.Sprintf("%s-%d", shortWarmPrefix, i)
						a.Phase = "warm"
						a.Stage = "warm"
						localIdx := i % len(shortKeys)
						a.Account = *shortAccountBase + localIdx
						a.WorkerIndex = targetWorkerIndex(i, len(targetBases), len(shortKeys))
						a.Plan = planTime.Sub(tMeasureStart).Microseconds()
						if shortActive.Load() >= int64(*shortLimit) {
							a.Result = "dropped"
							continue
						}
						a.Active = int(shortActive.Add(1))
						shortWG.Add(1)
						go func(row *arrival, originBase, key string) {
							defer shortWG.Done()
							defer shortActive.Add(-1)
							execOneShort(row, originBase, key, false)
						}(a, targetBases[a.WorkerIndex], shortKeys[localIdx])
					}
				}
			}

			// Steady / segmented stages starting precisely at T0 (tMeasureStart)
			rowIdx := 0
			for stgIdx, stg := range stages {
				if stg.Planned <= 0 || stg.Rate <= 0 {
					continue
				}
				for j := 0; j < stg.Planned; j++ {
					a := &shortRows[rowIdx]
					a.ID = fmt.Sprintf("%s-%d-%d", shortPrefix, stgIdx, j)
					a.Phase = "window"
					a.Stage = stg.Name
					localIdx := rowIdx % len(shortKeys)
					a.Account = *shortAccountBase + localIdx
					a.WorkerIndex = targetWorkerIndex(rowIdx, len(targetBases), len(shortKeys))
					a.Plan = stg.StartUs + int64(j)*1_000_000/int64(stg.Rate)
					rowIdx++

					planTime := tMeasureStart.Add(time.Duration(a.Plan) * time.Microsecond)
					if !sleepCtx(stopNewCtx, time.Until(planTime)) || !time.Now().Before(tMeasureEnd) {
						// Strict T1 cutoff: never dispatch new short arrivals past tMeasureEnd.
						a.Result = "late_cutoff"
						shortSchedCnt.Add(1)
						shortLateCutoffCnt.Add(1)
						continue
					}
					shortSchedCnt.Add(1)
					if shortActive.Load() >= int64(*shortLimit) {
						a.Result = "dropped"
						shortDropCnt.Add(1)
						continue
					}
					a.Active = int(shortActive.Add(1))
					shortWG.Add(1)
					go func(row *arrival, originBase, key string) {
						defer shortWG.Done()
						defer shortActive.Add(-1)
						execOneShort(row, originBase, key, true)
					}(a, targetBases[a.WorkerIndex], shortKeys[localIdx])
				}
			}
		}()
	}

	// Wait until T1 on the single monotonic clock, then drain both workloads cleanly
	time.Sleep(time.Until(tMeasureEnd))
	actualMeasureDurNs.CompareAndSwap(0, time.Since(tMeasureStart).Nanoseconds())
	longWG.Wait()
	shortWG.Wait()
	actualDrainSec := round3(math.Max(0.0, time.Since(tMeasureEnd).Seconds()))
	close(pairStop)
	bgWG.Wait()

	var postDrainTel json.RawMessage
	var postDrainTelByWorker map[string]json.RawMessage
	if len(telBases) > 0 {
		postDrainTelByWorker, _, _ = fanoutTel(http.MethodGet, "/__bench__/telemetry")
		if len(telBases) == 1 {
			postDrainTel = postDrainTelByWorker["w0"]
		}
	}

	// Drain mock and catch up late-arriving mock events so zero events or dropped_events are missed.
	var mockAfter mockStats
	if mockBase != "" {
		_ = pollMockOnce()
		for deadline := time.Now().Add(2 * time.Second); ; time.Sleep(50 * time.Millisecond) {
			if err := doJSON(ctrl, http.MethodGet, mockBase+"/__mock__/stats", &mockAfter); err != nil {
				return fmt.Errorf("post-drain mock stats: %w", err)
			}
			if (mockAfter.ActiveStreams == 0 && mockAfter.InFlight == 0) || time.Now().After(deadline) {
				break
			}
		}
		if err := pollMockOnce(); err != nil {
			return fmt.Errorf("post-drain mock events: %w", err)
		}
		_ = doJSON(ctrl, http.MethodGet, mockBase+"/__mock__/stats", &mockAfter)
	}
	longPairer.Finalize()

	// Write per-request records and mock events files for full independent + combined reconciliation.
	if *longRecordsFile != "" {
		raw, err := json.Marshal(longRecords)
		if err != nil {
			return fmt.Errorf("marshal long records: %w", err)
		}
		if err := os.WriteFile(*longRecordsFile, raw, 0o600); err != nil {
			return fmt.Errorf("write long records: %w", err)
		}
	}
	allShortRecords := make([]arrival, 0, len(shortWarmRows)+len(shortRows))
	for _, r := range shortWarmRows {
		if r.ID != "" {
			allShortRecords = append(allShortRecords, r)
		}
	}
	allShortRecords = append(allShortRecords, shortRows...)
	if *shortRecordsFile != "" {
		raw, err := json.Marshal(allShortRecords)
		if err != nil {
			return fmt.Errorf("marshal short records: %w", err)
		}
		if err := os.WriteFile(*shortRecordsFile, raw, 0o600); err != nil {
			return fmt.Errorf("write short records: %w", err)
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
			return fmt.Errorf("write mock events: %w", err)
		}
	}

	windowNs := tMeasureEnd.Sub(tMeasureStart).Nanoseconds()
	if windowNs <= 0 {
		windowNs = actualMeasureDurNs.Load()
	}
	measuredWinSec := float64(windowNs) / 1e9
	windowUs := windowNs / 1000

	// Partition mock events for response plan audit & short pairing
	mockEventsByID := make(map[string][]mockAttemptEvent, len(collectedMockEvents))
	planAudit := responsePlanAudit{
		LongPlanCounts:  make(map[string]int),
		ShortPlanCounts: make(map[string]int),
	}
	var longUpTTFTs, shortUpTTFTs []int64
	for _, ev := range collectedMockEvents {
		if ev.IsProbe || ev.BenchID == "" {
			continue
		}
		mockEventsByID[ev.BenchID] = append(mockEventsByID[ev.BenchID], ev)
		planKey := ev.ResponsePlan
		if planKey == "" {
			planKey = "<none>"
		}
		switch {
		case strings.HasPrefix(ev.BenchID, longPrefix+"-"):
			planAudit.LongEvents++
			planAudit.LongPlanCounts[planKey]++
			if ev.FirstContentUs >= 0 {
				longUpTTFTs = append(longUpTTFTs, ev.FirstContentUs)
			}
			if ev.ResponsePlan != "long" || !ev.Stream {
				planAudit.PlanMismatches++
			}
		case strings.HasPrefix(ev.BenchID, shortPrefix+"-") || strings.HasPrefix(ev.BenchID, shortWarmPrefix+"-"):
			planAudit.ShortEvents++
			planAudit.ShortPlanCounts[planKey]++
			if ev.FirstContentUs >= 0 {
				shortUpTTFTs = append(shortUpTTFTs, ev.FirstContentUs)
			}
			if ev.ResponsePlan != "short" || (ev.Stream != (*shortFrames > 0) && !ev.RidPresent && !*allowShortUpstreamStream) {
				planAudit.PlanMismatches++
			}
		}
	}
	planAudit.LongUpstreamTTFTMs = computeDistMs(longUpTTFTs)
	planAudit.ShortUpstreamTTFTMs = computeDistMs(shortUpTTFTs)

	// Build long summary
	lStarted, lCompleted, lErrCnt := longStarted.Load(), longCompleted.Load(), longErrCnt.Load()
	lWinStarted, lWinCompleted, lWinErrCnt := longWinStarted.Load(), longWinCompleted.Load(), longWinErrCnt.Load()
	lDrainTO := longDrainTO.Load()
	lNegAdded := longPairer.negativeAddedWin.Load()
	lMultiAttempt := longPairer.multiAttemptExcluded.Load()
	lUpstreamTotal := longPairer.upstreamAttemptsTotal.Load()
	lClientTTFT, lAddedTTFT := longPairer.clientWin.Summary(), longPairer.addedWin.Summary()
	var lMinAddedMs *float64
	if longPairer.hasNegativeAdded {
		v := round3(float64(longPairer.minAddedWinUs) / 1000.0)
		lMinAddedMs = &v
	}
	activeNs := longActiveStreamNs.Load()
	exactAvgActive := 0.0
	if windowNs > 0 {
		exactAvgActive = float64(activeNs) / float64(windowNs)
	}
	avgActive, avgWait := 0.0, 0.0
	if sampleCnt > 0 {
		avgActive = round3(float64(sumA) / float64(sampleCnt))
		avgWait = round3(float64(sumW) / float64(sampleCnt))
	}
	deliveredFPS := 0.0
	if windowNs > 0 {
		deliveredFPS = float64(longWinFrames.Load()) * 1e9 / float64(windowNs)
	}
	targetFPS := 0.0
	if *longConc > 0 && *longIntervalMs > 0 {
		targetFPS = round3(float64(*longConc) * (1000.0 / *longIntervalMs))
	}
	ratio := func(num, den int64) float64 {
		if den <= 0 {
			return 0
		}
		return round4(float64(num) / float64(den))
	}
	longPerWorkerOut := make(map[string]*workerLoadSummary, len(endpoints))
	longMapMu.Lock()
	for i := range endpoints {
		wid := fmt.Sprintf("w%d", i)
		if ws := longPerWorker[i]; ws != nil {
			cp := *ws
			longPerWorkerOut[wid] = &cp
		} else {
			longPerWorkerOut[wid] = &workerLoadSummary{}
		}
	}
	longMapMu.Unlock()

	var longReqBytesAvg float64
	if cnt := longReqBytesCount.Load(); cnt > 0 {
		longReqBytesAvg = round3(float64(longReqBytesSum.Load()) / float64(cnt))
	}

	longSummary := mixedLongSummary{
		Active:                    *longConc > 0,
		Concurrency:               *longConc,
		Pattern:                   *longPattern,
		TargetTTFTMs:              *longTTFTMs,
		TargetFrames:              *longFrames,
		TargetIntervalMs:          *longIntervalMs,
		TargetFramesPerSec:        targetFPS,
		RequestsStarted:           lStarted,
		StreamsCompleted:          lCompleted,
		StreamsWithFirstToken:     longWithFirst.Load(),
		HTTPErrors:                longHTTPErrs.Load(),
		NetErrors:                 longNetErrs.Load(),
		CorruptOrTruncatedStreams: longCorrupt.Load(),
		DrainTimedOut:             lDrainTO,
		ErrorCount:                lErrCnt,
		ErrorRate:                 ratio(lErrCnt, lStarted),
		WindowRequestsStarted:     lWinStarted,
		WindowStreamsCompleted:    lWinCompleted,
		WindowCompletionsInWindow: longWinCompletionsInWin.Load(),
		PeakCompletionsPerSec:     peakLongCompPerSec,
		WindowErrorCount:          lWinErrCnt,
		WindowErrorRate:           ratio(lWinErrCnt, lWinStarted),
		PolicyRejects:             longPolicyRejects.Load(),
		ResourceErrors:            longResourceErrs.Load(),
		StatusCounts:              longStatusCounts,
		ErrorReasons:              longErrorReasons,
		AvgActiveStreams:          avgActive,
		ExactAvgActiveStreams:     exactAvgActive,
		ActiveStreamNs:            activeNs,
		ActiveStreamSeconds:       float64(activeNs) / 1e9,
		PeakActiveStreams:         peakActive,
		AvgWaitingTTFT:            avgWait,
		PeakWaitingTTFT:           peakWaiting,
		WindowFrames:              longWinFrames.Load(),
		DeliveredFramesPerSec:     deliveredFPS,
		WireSSEEvents:             longWireSSEEvents.Load(),
		WireBytes:                 longWireBytes.Load(),
		RequestBytesAvg:           longReqBytesAvg,
		RequestBytesMax:           longReqBytesMax.Load(),
		ClientTTFTMs:              lClientTTFT,
		AddedTTFTMs:               lAddedTTFT,
		WarmupAddedTTFTMs:         longPairer.warmup.Summary(),
		NegativeAddedTTFTCount:    lNegAdded,
		MinAddedTTFTMs:            lMinAddedMs,
		MultiAttemptCount:         lMultiAttempt,
		UpstreamAttemptsTotal:     lUpstreamTotal,
		ITLMs:                     longITLHist.SummaryFull(),
		PerStreamMaxStallMs:       longPerStreamMaxStallHist.SummaryFull(),
		MaxStallMs:                round3(float64(longMaxStallUs.Load()) / 1000.0),
		MaxSilenceMs:              round3(float64(longMaxSilenceUs.Load()) / 1000.0),
		Integrity: integrityReport{
			MissingFrames:             longMiss.Load(),
			DuplicateFrames:           longDup.Load(),
			OutOfOrderFrames:          longOOO.Load(),
			TruncatedStreams:          longTrunc.Load(),
			StreamReadErrors:          longReadErrs.Load(),
			MissingUsageStreams:       longMissingUsage.Load(),
			UsageMismatchStreams:      longUsageMismatch.Load(),
			TrailingAfterDoneStreams:  longTrailingAfterDone.Load(),
			BlockProtocolErrors:       longBlockProtoErrs.Load(),
			StopReasonMismatchStreams: longStopReasonMismatch.Load(),
			SplicedStreams:            longSpliced.Load(),
		},
		PerWorker: longPerWorkerOut,
	}

	// Re-attribute short-request timeline bucket counts directly from exact per-request
	// microsecond event timestamps so sub-100ms stage boundaries never alias onto one ticker read.
	if len(timelinePoints) > 0 {
		nB := len(timelinePoints)
		bSched := make([]int64, nB)
		bSent := make([]int64, nB)
		bOK := make([]int64, nB)
		bDrop := make([]int64, nB)
		bLateCut := make([]int64, nB)
		bErr := make([]int64, nB)
		bPol := make([]int64, nB)
		bResErr := make([]int64, nB)
		bInFlight := make([]int64, nB)

		findBucket := func(tsUs int64) int {
			if tsUs < 0 || tsUs >= windowUs {
				return -1
			}
			idx := sort.Search(nB, func(i int) bool {
				return timelinePoints[i].bucketEndUs > tsUs
			})
			if idx < nB && tsUs >= timelinePoints[idx].bucketStartUs && tsUs < timelinePoints[idx].bucketEndUs {
				return idx
			}
			return -1
		}

		for _, r := range shortRows {
			if bi := findBucket(r.Plan); bi >= 0 {
				bSched[bi]++
			}
			if r.Result == "dropped" {
				evUs := r.Dispatch
				if evUs == 0 {
					evUs = r.Plan
				}
				if bi := findBucket(evUs); bi >= 0 {
					bDrop[bi]++
				}
				continue
			}
			if r.Result == "late_cutoff" {
				evUs := r.Dispatch
				if evUs == 0 {
					evUs = r.Plan
				}
				bi := findBucket(evUs)
				if bi < 0 && evUs >= windowUs {
					bi = nB - 1
				}
				if bi >= 0 {
					bLateCut[bi]++
				}
				continue
			}
			if r.Sent > 0 {
				if bi := findBucket(r.Sent); bi >= 0 {
					bSent[bi]++
				}
			}
			if r.End > 0 && r.End < windowUs {
				if bi := findBucket(r.End); bi >= 0 {
					if r.Result == "ok" {
						bOK[bi]++
					} else {
						bErr[bi]++
						if r.Status == http.StatusUnauthorized || r.Status == http.StatusTooManyRequests {
							bPol[bi]++
						} else {
							bResErr[bi]++
						}
					}
				}
			}
			if r.Dispatch > 0 {
				for bi := 0; bi < nB; bi++ {
					endUs := timelinePoints[bi].bucketEndUs
					if r.Dispatch <= endUs && (r.End == 0 || r.End > endUs) {
						bInFlight[bi]++
					}
				}
			}
		}

		var cumSched, cumSent, cumOK, cumDrop, cumLateCut, cumErr, cumPol, cumRes int64
		for bi := range timelinePoints {
			cumSched += bSched[bi]
			cumSent += bSent[bi]
			cumOK += bOK[bi]
			cumDrop += bDrop[bi]
			cumLateCut += bLateCut[bi]
			cumErr += bErr[bi]
			cumPol += bPol[bi]
			cumRes += bResErr[bi]
			timelinePoints[bi].ShortScheduledSec = bSched[bi]
			timelinePoints[bi].ShortScheduled = cumSched
			timelinePoints[bi].ShortSentSec = bSent[bi]
			timelinePoints[bi].ShortSent = cumSent
			timelinePoints[bi].ShortOKSec = bOK[bi]
			timelinePoints[bi].ShortOK = cumOK
			timelinePoints[bi].ShortDroppedSec = bDrop[bi]
			timelinePoints[bi].ShortDropped = cumDrop
			timelinePoints[bi].ShortLateCutoffSec = bLateCut[bi]
			timelinePoints[bi].ShortLateCutoff = cumLateCut
			timelinePoints[bi].ShortErrorsSec = bErr[bi]
			timelinePoints[bi].ShortErrors = cumErr
			timelinePoints[bi].ShortPolicyRejects = cumPol
			timelinePoints[bi].ShortResourceErrs = cumRes
			timelinePoints[bi].ShortInFlight = bInFlight[bi]
		}
	}

	// Build short summary (overall + per stage)
	shortOutcomes := make(map[string]int)
	shortPerWorker := make(map[string]int, len(endpoints))
	for i := range endpoints {
		shortPerWorker[fmt.Sprintf("w%d", i)] = 0
	}
	var sSchedVals, sQueueVals, sTTFTVals, sE2EVals, sAddTTFTVals, sAddE2EVals []int64
	sSent, sSentInWin, sCompInWin, sOK, sDropped, sLateCutoff, sLate, sDrainTO, sMissCnt, sPeak, sGoodputCnt := 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0
	sPolicy, sResErr := 0, 0
	sPairedOK, sUnpairedOK, sMultiExcl, sInvalidPair, sNegTTFT, sNegE2E := 0, 0, 0, 0, 0, 0
	var sMinNegTTFTUs, sMinNegE2EUs int64
	hasNegTTFT, hasNegE2E := false, false

	var sWireEvents, sWireBytes, sReqBytesSum, sReqBytesCnt, sReqBytesMax int64

	rowsByStage := make(map[string][]arrival, len(stages))
	for _, r := range shortRows {
		rowsByStage[r.Stage] = append(rowsByStage[r.Stage], r)
		shortOutcomes[fmt.Sprintf("%d/%s", r.Status, r.Result)]++
		sWireEvents += r.WireSSEEvents
		sWireBytes += r.WireBytes
		if r.RequestBytes > 0 {
			sReqBytesSum += r.RequestBytes
			sReqBytesCnt++
			if r.RequestBytes > sReqBytesMax {
				sReqBytesMax = r.RequestBytes
			}
		}
		if r.Result == "dropped" {
			sDropped++
			continue
		}
		if r.Result == "late_cutoff" {
			sLateCutoff++
			continue
		}
		if r.Result == "drain_timeout" {
			sDrainTO++
		}
		if r.Dispatch == 0 && r.Sent == 0 {
			sMissCnt++
			continue
		}
		if r.Dispatch > 0 {
			sSchedVals = append(sSchedVals, r.Dispatch-r.Plan)
		}
		if r.Active > sPeak {
			sPeak = r.Active
		}
		if r.Sent > 0 {
			sSent++
			shortPerWorker[fmt.Sprintf("w%d", r.WorkerIndex)]++
			sQueueVals = append(sQueueVals, r.Sent-r.Dispatch)
			if r.Sent < windowUs {
				sSentInWin++
			} else {
				sLate++
			}
		}
		if r.Status == http.StatusUnauthorized || r.Status == http.StatusTooManyRequests {
			sPolicy++
		} else if r.Result != "ok" {
			sResErr++
		}
		if r.Result == "ok" {
			sOK++
			if r.End < windowUs {
				sCompInWin++
			}
			e2e := r.End - r.Plan
			sE2EVals = append(sE2EVals, e2e)
			if e2e <= int64(*shortSLOMs)*1000 {
				sGoodputCnt++
			}
			fc := r.FirstContent
			if fc == 0 {
				fc = r.End
			}
			if fc >= r.Sent {
				sTTFTVals = append(sTTFTVals, fc-r.Sent)
			}
			if mockBase != "" {
				evs := mockEventsByID[r.ID]
				switch {
				case len(evs) == 0:
					sUnpairedOK++
				case len(evs) > 1:
					sMultiExcl++
				default:
					ev := evs[0]
					if ev.Status != 200 || ev.Outcome != "ok" || ev.FirstContentUs < 0 || ev.EndUs < 0 {
						sInvalidPair++
					} else {
						sPairedOK++
						addT := (fc - r.Sent) - ev.FirstContentUs
						if addT < 0 {
							sNegTTFT++
							if !hasNegTTFT || addT < sMinNegTTFTUs {
								sMinNegTTFTUs = addT
								hasNegTTFT = true
							}
						} else {
							sAddTTFTVals = append(sAddTTFTVals, addT)
						}
						addE := (r.End - r.Sent) - ev.EndUs
						if addE < 0 {
							sNegE2E++
							if !hasNegE2E || addE < sMinNegE2EUs {
								sMinNegE2EUs = addE
								hasNegE2E = true
							}
						} else {
							sAddE2EVals = append(sAddE2EVals, addE)
						}
					}
				}
			}
		}
	}

	perStageSummaries := make([]mixedShortStageSummary, 0, len(stages))
	for _, stg := range stages {
		sRows := rowsByStage[stg.Name]
		stgOutcomes := make(map[string]int)
		var stSched, stQueue, stTTFT, stE2E, stAddTTFT, stAddE2E []int64
		stSent, stSentIn, stCompIn, stOK, stDrop, stLateCut, stLateW, stDrainTO, stPeak, stGood, stPol, stRes := 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0
		for _, r := range sRows {
			stgOutcomes[fmt.Sprintf("%d/%s", r.Status, r.Result)]++
			if r.Result == "dropped" {
				stDrop++
				continue
			}
			if r.Result == "late_cutoff" {
				stLateCut++
				continue
			}
			if r.Result == "drain_timeout" {
				stDrainTO++
			}
			if r.Dispatch > 0 {
				stSched = append(stSched, r.Dispatch-r.Plan)
			}
			if r.Active > stPeak {
				stPeak = r.Active
			}
			if r.Sent > 0 {
				stSent++
				stQueue = append(stQueue, r.Sent-r.Dispatch)
				if r.Sent >= stg.StartUs && r.Sent < stg.EndUs {
					stSentIn++
				} else if r.Sent >= stg.EndUs {
					stLateW++
				}
			}
			if r.Status == http.StatusUnauthorized || r.Status == http.StatusTooManyRequests {
				stPol++
			} else if r.Result != "ok" {
				stRes++
			}
			if r.Result == "ok" {
				stOK++
				if r.End >= stg.StartUs && r.End < stg.EndUs {
					stCompIn++
				}
				e2e := r.End - r.Plan
				stE2E = append(stE2E, e2e)
				if e2e <= int64(*shortSLOMs)*1000 {
					stGood++
				}
				fc := r.FirstContent
				if fc == 0 {
					fc = r.End
				}
				if fc >= r.Sent {
					stTTFT = append(stTTFT, fc-r.Sent)
				}
				if mockBase != "" {
					if evs := mockEventsByID[r.ID]; len(evs) == 1 && evs[0].Status == 200 && evs[0].Outcome == "ok" && evs[0].FirstContentUs >= 0 && evs[0].EndUs >= 0 {
						if d := (fc - r.Sent) - evs[0].FirstContentUs; d >= 0 {
							stAddTTFT = append(stAddTTFT, d)
						}
						if d := (r.End - r.Sent) - evs[0].EndUs; d >= 0 {
							stAddE2E = append(stAddE2E, d)
						}
					}
				}
			}
		}
		perStageSummaries = append(perStageSummaries, mixedShortStageSummary{
			Name:              stg.Name,
			TargetRPS:         stg.Rate,
			DurationSec:       stg.DurationSec,
			ExpectedScheduled: stg.Planned,
			Scheduled:         len(sRows),
			Sent:              stSent,
			SentInStage:       stSentIn,
			CompletedInStage:  stCompIn,
			OK:                stOK,
			Dropped:           stDrop,
			LateCutoff:        stLateCut,
			LateWrites:        stLateW,
			DrainTimedOut:     stDrainTO,
			PolicyRejects:     stPol,
			ResourceErrors:    stRes,
			ScheduledRPS:      round4(float64(len(sRows)) / stg.DurationSec),
			SentRPS:           round4(float64(stSentIn) / stg.DurationSec),
			CompleteRPS:       round4(float64(stCompIn) / stg.DurationSec),
			CohortRPS:         round4(float64(stOK) / stg.DurationSec),
			Goodput:           round4(float64(stGood) / stg.DurationSec),
			PeakInFlight:      stPeak,
			Outcomes:          stgOutcomes,
			SchedulerMs:       computeDistMs(stSched),
			ClientQueueMs:     computeDistMs(stQueue),
			ClientTTFTMs:      computeDistMs(stTTFT),
			E2EMs:             computeDistMs(stE2E),
			AddedTTFTMs:       computeDistMs(stAddTTFT),
			AddedE2EMs:        computeDistMs(stAddE2E),
		})
	}

	var sMinTTFTPtr, sMinE2EPtr *float64
	if hasNegTTFT {
		v := round4(float64(sMinNegTTFTUs) / 1000.0)
		sMinTTFTPtr = &v
	}
	if hasNegE2E {
		v := round4(float64(sMinNegE2EUs) / 1000.0)
		sMinE2EPtr = &v
	}
	warmSentCnt := 0
	for _, r := range shortWarmRows {
		if r.Sent != 0 {
			warmSentCnt++
		}
	}
	var sReqBytesAvg float64
	if sReqBytesCnt > 0 {
		sReqBytesAvg = round3(float64(sReqBytesSum) / float64(sReqBytesCnt))
	}
	shortSummary := mixedShortSummary{
		Active:                 totalShortPlanned > 0,
		ConfiguredRate:         *shortRate,
		TargetTTFTMs:           *shortTTFTMs,
		TargetFrames:           *shortFrames,
		TargetIntervalMs:       *shortIntervalMs,
		SLOMs:                  *shortSLOMs,
		InFlightLimit:          *shortLimit,
		Stages:                 stages,
		ExpectedScheduled:      totalShortPlanned,
		Scheduled:              len(shortRows),
		WarmupSent:             warmSentCnt,
		Sent:                   sSent,
		SentInWindow:           sSentInWin,
		CompletedInWindow:      sCompInWin,
		OK:                     sOK,
		Dropped:                sDropped,
		LateCutoff:             sLateCutoff,
		LateWrites:             sLate,
		DrainTimedOut:          sDrainTO,
		ScheduleMissCount:      sMissCnt,
		PolicyRejects:          sPolicy,
		ResourceErrors:         sResErr,
		ScheduledRPS:           round4(float64(len(shortRows)) / measuredWinSec),
		SentRPS:                round4(float64(sSentInWin) / measuredWinSec),
		CompleteRPS:            round4(float64(sCompInWin) / measuredWinSec),
		CohortRPS:              round4(float64(sOK) / measuredWinSec),
		Goodput:                round4(float64(sGoodputCnt) / measuredWinSec),
		PeakInFlight:           sPeak,
		WireSSEEvents:          sWireEvents,
		WireBytes:              sWireBytes,
		RequestBytesAvg:        sReqBytesAvg,
		RequestBytesMax:        sReqBytesMax,
		Outcomes:               shortOutcomes,
		SchedulerMs:            computeDistMs(sSchedVals),
		ClientQueueMs:          computeDistMs(sQueueVals),
		ClientTTFTMs:           computeDistMs(sTTFTVals),
		E2EMs:                  computeDistMs(sE2EVals),
		AddedTTFTMs:            computeDistMs(sAddTTFTVals),
		AddedE2EMs:             computeDistMs(sAddE2EVals),
		PairedOKCount:          sPairedOK,
		UnpairedOKCount:        sUnpairedOK,
		MultiAttemptExcluded:   sMultiExcl,
		InvalidPairingCount:    sInvalidPair,
		NegativeAddedTTFTCount: sNegTTFT,
		MinAddedTTFTMs:         sMinTTFTPtr,
		NegativeAddedE2ECount:  sNegE2E,
		MinAddedE2EMs:          sMinE2EPtr,
		PerStage:               perStageSummaries,
		PerWorker:              shortPerWorker,
	}

	// Validity checks (zero-load side is never required to produce samples!)
	droppedEv := max(mockDroppedEvents.Load(), longPairer.droppedEvents.Load())
	droppedTim := longPairer.droppedMock.Load()
	invalid := make([]string, 0)
	if *longConc > 0 {
		if lCompleted == 0 {
			invalid = append(invalid, "long:zero_completed_streams")
		}
		if lWinStarted == 0 {
			invalid = append(invalid, "long:zero_window_requests_started")
		}
		if lClientTTFT.Count == 0 {
			invalid = append(invalid, "long:zero_window_ttft_samples")
		}
		if mockBase != "" && lAddedTTFT.Count == 0 && lMultiAttempt == 0 {
			invalid = append(invalid, "long:zero_paired_window_ttft_samples")
		}
		if lDrainTO > 0 {
			invalid = append(invalid, fmt.Sprintf("long:drain_timed_out=%d", lDrainTO))
		}
		if lNegAdded > 0 {
			invalid = append(invalid, fmt.Sprintf("long:negative_added_ttft=%d", lNegAdded))
		}
		if lStarted != lCompleted+lErrCnt {
			invalid = append(invalid, fmt.Sprintf("long:request_accounting_mismatch:started=%d,completed=%d,errors=%d", lStarted, lCompleted, lErrCnt))
		}
	}
	if totalShortPlanned > 0 {
		if len(shortRows) != totalShortPlanned || sMissCnt > 0 {
			invalid = append(invalid, fmt.Sprintf("short:missed_dispatch(expected=%d,scheduled=%d,sent=%d,dropped=%d,missed=%d)", totalShortPlanned, len(shortRows), sSent, sDropped, sMissCnt))
		}
		if sLateCutoff > 0 {
			invalid = append(invalid, fmt.Sprintf("short:late_cutoff=%d", sLateCutoff))
		}
		if sDrainTO > 0 {
			invalid = append(invalid, fmt.Sprintf("short:drain_timed_out=%d", sDrainTO))
		}
		if mockBase != "" && sUnpairedOK > 0 {
			invalid = append(invalid, fmt.Sprintf("short:unpaired_ok_requests=%d", sUnpairedOK))
		}
		if mockBase != "" && sInvalidPair > 0 {
			invalid = append(invalid, fmt.Sprintf("short:invalid_upstream_pairing=%d", sInvalidPair))
		}
		if sNegTTFT > 0 {
			invalid = append(invalid, fmt.Sprintf("short:negative_added_ttft=%d", sNegTTFT))
		}
		if sNegE2E > 0 {
			invalid = append(invalid, fmt.Sprintf("short:negative_added_e2e=%d", sNegE2E))
		}
	}
	if planAudit.PlanMismatches > 0 {
		invalid = append(invalid, fmt.Sprintf("response_plan_mismatch=%d", planAudit.PlanMismatches))
	}
	if droppedTim > 0 {
		invalid = append(invalid, fmt.Sprintf("mock_dropped_timings=%d", droppedTim))
	}
	if droppedEv > 0 {
		invalid = append(invalid, fmt.Sprintf("mock_dropped_events=%d", droppedEv))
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

	return json.NewEncoder(os.Stdout).Encode(mixedReport{
		Prefix:                     idPrefix,
		ConfiguredWindowSec:        effectiveDurSec,
		MeasuredWindowSec:          measuredWinSec,
		MeasuredWindowNs:           windowNs,
		WindowStartUnixUs:          tMeasureStart.UnixMicro(),
		WindowEndUnixUs:            tMeasureEnd.UnixMicro(),
		RampSec:                    *rampSec,
		DrainTimeoutSec:            round3(effectiveDrain),
		ActualDrainSec:             actualDrainSec,
		ValidRun:                   len(invalid) == 0,
		InvalidReasons:             invalid,
		Long:                       longSummary,
		Short:                      shortSummary,
		ResponsePlanAudit:          planAudit,
		Timeline:                   timelinePoints,
		MockDroppedTimings:         droppedTim,
		MockDroppedEvents:          droppedEv,
		MockAfterDrain:             mockAfter,
		WindowTelemetry:            windowTel,
		PostDrainTelemetry:         postDrainTel,
		ResetTelemetryByWorker:     resetTelByWorker,
		WindowTelemetryByWorker:    windowTelByWorker,
		PostDrainTelemetryByWorker: postDrainTelByWorker,
		TelemetryResetSkewMs:       resetSkewMs,
		TelemetryBarrierSkewMs:     barrierSkewMs,
	})
}
