package bot

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptrace"
	"net/url"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/leksika1/master-kassa/go/internal/services"
)

var errTelegram = errors.New("Telegram request failed")
var errRejected = errors.New("Telegram rejected request")
var errNotSent = errors.New("Telegram connection failed before sending request")

type RetryAfter time.Duration

func (RetryAfter) Error() string { return "Telegram rate limit" }

type API struct {
	HTTP        *http.Client
	Base, Token string
}
type User struct {
	ID       int64
	Username string
}
type Message struct {
	ID   int64 `json:"message_id"`
	From *User `json:"from"`
	Chat struct {
		ID   int64
		Type string
	}
	Text        string
	ReplyTo     *Message  `json:"reply_to_message"`
	ReplyMarkup *Keyboard `json:"reply_markup"`
	Voice       *struct {
		FileID   string `json:"file_id"`
		FileSize int    `json:"file_size"`
		Duration int
	}
}
type Callback struct {
	ID, Data string
	From     User
	Message  *Message
}
type Update struct {
	ID       int64 `json:"update_id"`
	Message  *Message
	Callback *Callback `json:"callback_query"`
}

func (a *API) request(ctx context.Context, method, contentType string, body io.Reader, out any) error {
	var connected atomic.Bool
	_, traceable := a.HTTP.Transport.(*http.Transport)
	if traceable || a.HTTP.Transport == nil {
		ctx = httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{
			GotConn: func(httptrace.GotConnInfo) { connected.Store(true) },
		})
		traceable = true
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(a.Base, "/")+"/bot"+a.Token+"/"+method, body)
	if err != nil {
		return errTelegram
	}
	req.Header.Set("Content-Type", contentType)
	resp, err := a.HTTP.Do(req)
	if err != nil {
		// net/http assigns a connection after dialing and any proxy or TLS handshake.
		if traceable && !connected.Load() {
			return errNotSent
		}
		return errTelegram
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 && resp.StatusCode < 500 && resp.StatusCode != 408 && resp.StatusCode != 429 {
		return errRejected
	}
	var envelope struct {
		OK         bool
		ErrorCode  int `json:"error_code"`
		Result     json.RawMessage
		Parameters struct {
			Retry int `json:"retry_after"`
		}
	}
	if json.NewDecoder(io.LimitReader(resp.Body, 16<<20)).Decode(&envelope) != nil {
		return errTelegram
	}
	if (resp.StatusCode == 429 || envelope.ErrorCode == 429) && envelope.Parameters.Retry > 0 {
		return RetryAfter(time.Duration(envelope.Parameters.Retry) * time.Second)
	}
	if !envelope.OK && envelope.ErrorCode >= 400 && envelope.ErrorCode < 500 && envelope.ErrorCode != 408 && envelope.ErrorCode != 429 {
		return errRejected
	}
	if !envelope.OK || resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return errTelegram
	}
	if out != nil && json.Unmarshal(envelope.Result, out) != nil {
		return errTelegram
	}
	return nil
}
func (a *API) call(ctx context.Context, method string, data any, out any) error {
	body, err := json.Marshal(data)
	if err != nil {
		return errTelegram
	}
	return a.request(ctx, method, "application/json", bytes.NewReader(body), out)
}
func (a *API) Me(ctx context.Context) (User, error) {
	backoff := time.Second
	for ctx.Err() == nil {
		var user User
		attempt, cancel := context.WithTimeout(ctx, 20*time.Second)
		err := a.call(attempt, "getMe", struct{}{}, &user)
		cancel()
		if err == nil && user.ID > 0 && user.Username != "" {
			return user, nil
		}
		if errors.Is(err, errRejected) {
			return User{}, err
		}
		if !waitTelegramRetry(ctx, backoff, err) {
			break
		}
		backoff = min(2*backoff, 5*time.Second)
	}
	return User{}, ctx.Err()
}

func waitTelegramRetry(ctx context.Context, delay time.Duration, err error) bool {
	var limited RetryAfter
	if errors.As(err, &limited) {
		delay = max(delay, time.Duration(limited))
	}
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}
func (a *API) updates(ctx context.Context, offset int64, timeout int) ([]Update, error) {
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	var result []Update
	err := a.call(ctx, "getUpdates", map[string]any{"offset": offset, "timeout": timeout, "allowed_updates": []string{"callback_query", "message"}}, &result)
	return result, err
}
func (a *API) acknowledge(ctx context.Context, offset int64) error {
	var ignored []Update
	return a.call(ctx, "getUpdates", map[string]any{"offset": offset, "timeout": 0, "limit": 1,
		"allowed_updates": []string{"callback_query", "message"}}, &ignored)
}
func (a *API) Send(ctx context.Context, chat int64, text string, markup any) (Message, error) {
	request := map[string]any{"chat_id": chat, "text": text}
	if markup != nil {
		request["reply_markup"] = markup
	}
	var sent Message
	err := a.call(ctx, "sendMessage", request, &sent)
	if err == nil && sent.ID <= 0 {
		err = errTelegram
	}
	return sent, err
}
func (a *API) answer(ctx context.Context, callback string) error {
	return a.call(ctx, "answerCallbackQuery", map[string]string{"callback_query_id": callback}, nil)
}
func (a *API) photo(ctx context.Context, chat int64, caption string, markup Keyboard, png []byte) error {
	var body bytes.Buffer
	form := multipart.NewWriter(&body)
	data, err := json.Marshal(markup)
	if err != nil {
		return errTelegram
	}
	if form.WriteField("chat_id", strconv.FormatInt(chat, 10)) != nil ||
		form.WriteField("caption", caption) != nil || form.WriteField("reply_markup", string(data)) != nil {
		return errTelegram
	}
	file, err := form.CreateFormFile("photo", "order-qr.png")
	if err != nil {
		return errTelegram
	}
	if _, err = file.Write(png); err != nil || form.Close() != nil {
		return errTelegram
	}
	return a.request(ctx, "sendPhoto", form.FormDataContentType(), &body, nil)
}
func (a *API) download(ctx context.Context, fileID string) (audio []byte, failure error) {
	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	defer func() {
		if failure != nil {
			failure = services.FlowError("Не удалось скачать запись. Повторите попытку или пришлите текст.")
		}
	}()

	var result struct {
		Path string `json:"file_path"`
	}
	if err := a.call(ctx, "getFile", map[string]string{"file_id": fileID}, &result); err != nil {
		return nil, err
	}
	if result.Path == "" {
		return nil, errTelegram
	}
	// Bot API files are relative to the configured API base.
	parts := strings.Split(result.Path, "/")
	for i, part := range parts {
		if part == "." || part == ".." {
			return nil, errTelegram
		}
		parts[i] = url.PathEscape(part)
	}
	target := strings.TrimRight(a.Base, "/") + "/file/bot" + a.Token + "/" + strings.Join(parts, "/")
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, target, nil)
	if err != nil {
		return nil, errTelegram
	}
	resp, err := a.HTTP.Do(req)
	if err != nil {
		return nil, errTelegram
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, errTelegram
	}
	const maxAudio = 19_000_000
	data, err := io.ReadAll(io.LimitReader(resp.Body, maxAudio+1))
	if err != nil || len(data) > maxAudio {
		return nil, errTelegram
	}
	return data, nil
}
