package config

import (
	"errors"
	"fmt"
	"math"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"
	"unicode"

	"github.com/joho/godotenv"
)

type Settings struct {
	DatabaseURL, CodifierPath, BusinessKey                        string
	Owners, Masters                                               []int64
	TelegramToken, TelegramProxy, TelegramBase                    string
	MCPMode, MCPToken, MCPURL, MCPSchema, ReturnURL               string
	MCPTimeout                                                    time.Duration
	MCPAttempts                                                   int
	LLMBase, LLMKey, LLMModel, LLMProxy                           string
	STTMode, STTBase, STTKey, STTModel, STTDevice, STTComputeType string
	PollInterval, ReminderAfter                                   time.Duration
	STTTimeout                                                    time.Duration
	STTCPUThreads                                                 int
	OwnerDigestEnabled                                            bool
	OwnerDigestTime                                               string
}

func Load() (Settings, error) {
	file := LocalPath(".env")
	values, err := godotenv.Read(file)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return Settings{}, errors.New("cannot read .env")
	}
	get := func(key, fallback string) string {
		if value := os.Getenv(key); value != "" {
			return value
		}
		if value := values[key]; value != "" {
			return value
		}
		return fallback
	}
	s := Settings{
		DatabaseURL: get("DATABASE_URL", ""), CodifierPath: get("CODIFIER_PATH", "codifiers/auto_service.yaml"),
		BusinessKey: get("BUSINESS_KEY", "demo"), TelegramToken: get("TELEGRAM_BOT_TOKEN", ""),
		TelegramProxy: get("TELEGRAM_PROXY", ""), TelegramBase: get("TELEGRAM_API_BASE", "https://api.telegram.org"),
		MCPMode: get("MCP_MODE", "fake"), MCPToken: get("YOOKASSA_MCP_TOKEN", ""),
		MCPURL: get("MCP_URL", "https://mcp.yookassa.ru/hackathon"), MCPSchema: get("MCP_TOOLS_SCHEMA", ""),
		ReturnURL: get("PAYMENT_RETURN_URL", "https://t.me/"), LLMBase: get("LLM_BASE_URL", ""),
		LLMKey: get("LLM_API_KEY", ""), LLMModel: get("LLM_MODEL", ""), LLMProxy: get("LLM_PROXY", ""),
		STTMode: get("STT_MODE", "local"), STTBase: get("STT_BASE_URL", ""), STTKey: get("STT_API_KEY", ""),
		STTModel: get("STT_MODEL", ""), STTDevice: get("STT_DEVICE", "cpu"),
		STTComputeType: get("STT_COMPUTE_TYPE", "int8"), OwnerDigestTime: get("OWNER_DIGEST_TIME", "09:00"),
	}
	if s.DatabaseURL == "" {
		u := url.URL{Scheme: "postgresql", User: url.User("master_kassa"), Host: get("DATABASE_HOST", "127.0.0.1") + ":5432", Path: "/master_kassa"}
		if password := get("POSTGRES_PASSWORD", ""); password != "" {
			u.User = url.UserPassword("master_kassa", password)
		}
		s.DatabaseURL = u.String()
	}
	s.DatabaseURL = PostgresURL(s.DatabaseURL)
	if s.MCPMode != "fake" && s.MCPMode != "real" {
		return s, errors.New("invalid MCP_MODE")
	}
	if s.STTMode != "local" && s.STTMode != "api" {
		return s, errors.New("invalid STT_MODE")
	}
	if s.STTDevice != "cpu" && s.STTDevice != "cuda" && s.STTDevice != "auto" {
		return s, errors.New("invalid STT_DEVICE")
	}
	for name, value := range map[string]string{"TELEGRAM_PROXY": s.TelegramProxy, "LLM_PROXY": s.LLMProxy} {
		if value != "" && !validProxy(value) {
			return s, fmt.Errorf("invalid %s", name)
		}
	}
	s.Owners, err = ids(get("OWNER_TG_IDS", ""))
	if err != nil {
		return s, errors.New("invalid OWNER_TG_IDS")
	}
	s.Masters, err = ids(get("MASTER_TG_IDS", ""))
	if err != nil {
		return s, errors.New("invalid MASTER_TG_IDS")
	}
	s.STTCPUThreads, err = strconv.Atoi(get("STT_CPU_THREADS", strconv.Itoa(runtime.GOMAXPROCS(0))))
	if err != nil || s.STTCPUThreads < 1 {
		return s, errors.New("invalid STT_CPU_THREADS")
	}
	s.MCPAttempts, err = strconv.Atoi(get("MCP_READ_ATTEMPTS", "3"))
	if err != nil || s.MCPAttempts < 1 || s.MCPAttempts > 5 {
		return s, errors.New("invalid MCP_READ_ATTEMPTS")
	}
	for _, field := range []struct {
		name, fallback string
		unit, maximum  time.Duration
		target         *time.Duration
	}{
		{"MCP_TIMEOUT_SECONDS", "12", time.Second, 120 * time.Second, &s.MCPTimeout},
		{"STT_TIMEOUT_SECONDS", "30", time.Second, 120 * time.Second, &s.STTTimeout},
		{"POLL_SECONDS", "5", time.Second, time.Duration(1<<63 - 1), &s.PollInterval},
	} {
		n, err := strconv.ParseFloat(get(field.name, field.fallback), 64)
		d := time.Duration(n * float64(field.unit))
		if err != nil || d <= 0 || d > field.maximum {
			return s, fmt.Errorf("invalid %s", field.name)
		}
		*field.target = d
	}
	s.ReminderAfter, err = reminderInterval(get("REMINDER_HOURS", "24"))
	if err != nil {
		return s, err
	}
	production, err := parseBool(get("PRODUCTION", "false"))
	if err != nil {
		return s, errors.New("invalid PRODUCTION")
	}
	if production && (s.MCPMode != "real" || strings.TrimSpace(s.MCPToken) == "") {
		return s, errors.New("Для production укажите MCP_MODE=real и YOOKASSA_MCP_TOKEN.")
	}
	if s.MCPMode == "real" && len(s.Owners) == 0 {
		return s, errors.New("Укажите OWNER_TG_IDS для MCP_MODE=real.")
	}
	switch strings.ToLower(strings.TrimSpace(get("OWNER_DIGEST_ENABLED", "false"))) {
	case "true", "1", "yes", "on", "t", "y":
		s.OwnerDigestEnabled = true
	case "false", "0", "no", "off", "f", "n":
	default:
		return s, errors.New("invalid OWNER_DIGEST_ENABLED")
	}
	if _, err := time.Parse("15:04:05", s.OwnerDigestTime); err != nil {
		if _, err = time.Parse("15:04", s.OwnerDigestTime); err != nil {
			return s, errors.New("invalid OWNER_DIGEST_TIME")
		}
	}
	return s, nil
}

func reminderInterval(raw string) (time.Duration, error) {
	const maximum = time.Duration(1<<63-1) / 3
	hours, err := strconv.ParseFloat(strings.TrimSpace(raw), 64)
	if err != nil || math.IsNaN(hours) || hours <= 0 {
		return 0, errors.New("invalid REMINDER_HOURS")
	}
	if hours > float64(maximum)/float64(time.Hour) {
		return 0, errors.New("REMINDER_HOURS: Интервал напоминаний вне допустимого диапазона.")
	}
	if math.RoundToEven(hours*float64(time.Hour/time.Microsecond)) == 0 {
		return 0, errors.New("REMINDER_HOURS: Интервал напоминаний слишком мал.")
	}
	return min(time.Duration(hours*float64(time.Hour)), maximum), nil
}

func parseBool(value string) (bool, error) {
	switch strings.ToLower(strings.TrimSpace(value)) {
	case "true", "1", "yes", "on", "t", "y":
		return true, nil
	case "false", "0", "no", "off", "f", "n":
		return false, nil
	default:
		return false, errors.New("invalid boolean")
	}
}

func ids(raw string) ([]int64, error) {
	result := []int64{}
	for part := range strings.SplitSeq(raw, ",") {
		part = strings.TrimSpace(part)
		if part == "" {
			continue
		}
		id, err := strconv.ParseInt(part, 10, 64)
		if err != nil || id <= 0 {
			return nil, errors.New("invalid Telegram ID")
		}
		result = append(result, id)
	}
	return result, nil
}

func validProxy(raw string) bool {
	u, err := url.Parse(raw)
	if err != nil || strings.ContainsFunc(raw, unicode.IsSpace) {
		return false
	}
	port, err := strconv.Atoi(u.Port())
	return err == nil && port > 0 && port <= 65535 && u.Hostname() != "" &&
		(u.Scheme == "http" || u.Scheme == "https" || u.Scheme == "socks5") &&
		(u.Path == "" || u.Path == "/") && u.RawQuery == "" && u.Fragment == ""
}

func PostgresURL(value string) string {
	return strings.Replace(value, "postgresql+asyncpg://", "postgresql://", 1)
}

// LocalPath supports starting the binary from the repository root or the Go module.
func LocalPath(path string) string {
	if path == "" || filepath.IsAbs(path) {
		return path
	}
	if _, err := os.Stat(path); errors.Is(err, os.ErrNotExist) {
		parent := filepath.Join("..", path)
		if _, err := os.Stat(parent); err == nil {
			return parent
		}
	}
	return path
}

func HTTPClient(proxy string, timeout time.Duration) *http.Client {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	if proxy != "" {
		parsed, _ := url.Parse(proxy)
		transport.Proxy = http.ProxyURL(parsed)
	}
	return &http.Client{Transport: transport, Timeout: timeout,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}
