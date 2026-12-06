package mcp

import "time"

// ParseProviderTime accepts timestamps with an explicit UTC designator or offset.
func ParseProviderTime(value string) (time.Time, error) {
	if len(value) > 10 && value[10] == ' ' {
		value = value[:10] + "T" + value[11:]
	}
	for _, layout := range []string{time.RFC3339Nano, "2006-01-02T15:04:05Z0700", "2006-01-02T15:04Z07:00", "2006-01-02T15:04Z0700"} {
		if stamp, err := time.Parse(layout, value); err == nil {
			return stamp, nil
		}
	}
	return time.Time{}, ErrResponse
}
