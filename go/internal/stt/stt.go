package stt

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"mime/multipart"
	"net/http"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"time"

	"github.com/leksika1/master-kassa/go/internal/llm"
)

type Transcriber interface {
	Transcribe(context.Context, []byte) (string, error)
}
type API struct {
	HTTP             *http.Client
	Base, Key, Model string
}

var apiError = errors.New("Сервис распознавания недоступен. Повторите попытку или пришлите текст.")

func (s API) Transcribe(ctx context.Context, audio []byte) (string, error) {
	if s.Base == "" {
		s.Base = llm.DefaultBase
	}
	if s.Model == "" {
		s.Model = "whisper-1"
	}
	var body bytes.Buffer
	data := multipart.NewWriter(&body)
	file, err := data.CreateFormFile("file", "voice.ogg")
	if err != nil {
		return "", apiError
	}
	if _, err = file.Write(audio); err != nil {
		return "", apiError
	}
	if data.WriteField("model", s.Model) != nil || data.WriteField("language", "ru") != nil || data.Close() != nil {
		return "", apiError
	}
	for i := 0; i < 3; i++ {
		text, status, err := s.request(ctx, body.Bytes(), data.FormDataContentType())
		if err == nil && status >= 200 && status < 300 {
			return text, nil
		}
		if ctx.Err() != nil || err == nil && status != 408 && status != 409 && status != 429 && status < 500 {
			break
		}
	}
	return "", apiError
}
func (s API) request(ctx context.Context, body []byte, contentType string) (string, int, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(s.Base, "/")+"/audio/transcriptions", bytes.NewReader(body))
	if err != nil {
		return "", 0, err
	}
	req.Header.Set("Authorization", "Bearer "+s.Key)
	req.Header.Set("Content-Type", contentType)
	resp, err := s.HTTP.Do(req)
	if err != nil {
		return "", 0, err
	}
	defer resp.Body.Close()
	var result struct{ Text string }
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return "", resp.StatusCode, nil
	}
	err = json.NewDecoder(io.LimitReader(resp.Body, 4<<20)).Decode(&result)
	return result.Text, resp.StatusCode, err
}

type Local struct {
	Model, Device, ComputeType string
	CPUThreads                 int
	Timeout                    time.Duration
}

const transcribeScript = `import io, sys
from faster_whisper import WhisperModel
model = WhisperModel(sys.argv[1], device=sys.argv[2], compute_type=sys.argv[3], cpu_threads=int(sys.argv[4]))
segments, _ = model.transcribe(io.BytesIO(sys.stdin.buffer.read()), language="ru", vad_filter=True, beam_size=1, best_of=1)
sys.stdout.buffer.write(" ".join(segment.text.strip() for segment in segments).encode("utf-8"))
`

func (s Local) Transcribe(ctx context.Context, audio []byte) (string, error) {
	model := s.Model
	if model == "" {
		model = "large-v3-turbo"
	}
	python := os.Getenv("STT_PYTHON")
	if python == "" {
		python = "python"
	}
	if s.Timeout > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, s.Timeout)
		defer cancel()
	}
	command := exec.CommandContext(ctx, python, "-c", transcribeScript, model, s.Device, s.ComputeType, strconv.Itoa(s.CPUThreads))
	command.Stdin = bytes.NewReader(audio)
	output, err := command.Output()
	if err != nil || strings.TrimSpace(string(output)) == "" {
		return "", errors.New("Локальное распознавание недоступно. Проверьте модель или пришлите текст.")
	}
	return string(output), nil
}
