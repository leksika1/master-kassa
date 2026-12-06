package stt

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

func TestLocalCancellationTerminatesBlockedWhisperLoader(t *testing.T) {
	python := os.Getenv("GO_TEST_PYTHON")
	if python == "" {
		var err error
		python, err = exec.LookPath("python")
		if err != nil {
			t.Skip("Python is unavailable")
		}
	}
	t.Setenv("STT_PYTHON", python)
	dir := t.TempDir()
	marker := filepath.Join(dir, "loader-started")
	t.Setenv("PYTHONPATH", dir)
	t.Setenv("MK_TEST_LOADER_MARKER", marker)
	stub := `import os
from pathlib import Path
from threading import Event

def WhisperModel(*args, **kwargs):
    Path(os.environ["MK_TEST_LOADER_MARKER"]).touch()
    Event().wait()
`
	if err := os.WriteFile(filepath.Join(dir, "faster_whisper.py"), []byte(stub), 0600); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	done := make(chan error, 1)
	go func() {
		_, err := (Local{Device: "cpu", ComputeType: "int8", CPUThreads: 1, Timeout: time.Minute}).Transcribe(ctx, []byte("voice"))
		done <- err
	}()
	deadline := time.After(5 * time.Second)
	for {
		if _, err := os.Stat(marker); err == nil {
			break
		}
		select {
		case err := <-done:
			t.Fatalf("loader exited before reaching the blocking call: %v", err)
		case <-deadline:
			t.Fatal("loader did not start")
		case <-time.After(15 * time.Millisecond):
		}
	}
	cancel()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("cancelled transcription succeeded")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("shutdown waited for the Whisper model to finish loading")
	}
}
