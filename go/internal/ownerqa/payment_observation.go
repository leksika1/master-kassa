package ownerqa

import (
	"maps"
	"strings"
	"time"
)

const utcOffsetLayout = "2006-01-02T15:04:05-07:00"
const utcMicroLayout = "2006-01-02T15:04:05.000000-07:00"

func isoUTC(t time.Time) string {
	layout := utcOffsetLayout
	if t.Nanosecond()/1000 != 0 {
		layout = utcMicroLayout
	}
	return t.UTC().Format(layout)
}

// parseISO accepts the calendar datetime forms used by the provider, including
// a space separator and compact offsets. Naive times are interpreted as UTC
// only when the calling projection permits them.
func parseISO(value string, requireZone bool) (time.Time, bool) {
	if t, err := time.Parse(time.RFC3339Nano, value); err == nil && t.Year() > 0 {
		return t.Truncate(time.Microsecond), true
	}
	for _, dateFormat := range []string{time.DateOnly, "20060102"} {
		for _, separator := range []string{"T", " "} {
			for _, clockFormat := range []string{"15:04:05", "15:04", "15", "150405", "1504"} {
				for _, zoneFormat := range []string{"Z07:00:00", "Z07:00", "Z0700", "Z07", ""} {
					if zoneFormat == "" && requireZone {
						continue
					}
					t, err := time.Parse(dateFormat+separator+clockFormat+zoneFormat, value)
					if err == nil && t.Year() > 0 {
						return t.Truncate(time.Microsecond), true
					}
				}
			}
		}
		if !requireZone {
			if t, err := time.Parse(dateFormat, value); err == nil && t.Year() > 0 {
				return t, true
			}
		}
	}
	return time.Time{}, false
}

func providerTime(value any) *time.Time {
	if s, ok := value.(string); ok {
		if t, ok := parseISO(s, true); ok {
			t = t.UTC()
			return &t
		}
	}
	return nil
}

// PaymentObservation is the part of the current payment_ops row touched by the observation hook.
type PaymentObservation struct {
	ProviderPaidAt *time.Time
	Result         map[string]any
}

type PaymentObserver func(current *PaymentObservation, status string, invoice bool, payment, checkout map[string]any)

// ObservePayment mirrors checkout_metadata and record_payment_observation.
// The worker supplies validated provider data and owns persistence and locking.
func ObservePayment(current *PaymentObservation, status string, invoice bool, payment, checkout map[string]any) {
	if status == "succeeded" && current.ProviderPaidAt == nil {
		current.ProviderPaidAt = providerTime(payment["captured_at"])
		if current.ProviderPaidAt == nil {
			current.ProviderPaidAt = providerTime(payment["paid_at"])
		}
	}
	if len(checkout) == 0 {
		checkout = payment
	}
	expiration := checkout["expires_at"]
	if !invoice {
		confirmation, _ := checkout["confirmation"].(map[string]any)
		expiration = confirmation["expires_at"]
	}
	cancellation, _ := checkout["cancellation_details"].(map[string]any)
	metadata := make(map[string]any)
	for _, key := range []string{"checkout_expires_at", "checkout_expired"} {
		if v, exists := payment[key]; exists {
			metadata[key] = v
		}
	}
	if expires := providerTime(expiration); expires != nil {
		metadata["checkout_expires_at"] = isoUTC(*expires)
	}
	if checkout["status"] == "expired" || cancellation["reason"] == "expired_on_confirmation" {
		metadata["checkout_expired"] = true
	}
	if len(metadata) != 0 {
		result := make(map[string]any, len(current.Result)+len(metadata))
		maps.Copy(result, current.Result)
		maps.Copy(result, metadata)
		current.Result = result
	}
}

func hasCheckoutURL(data map[string]any) bool {
	url := data["url"]
	if !truthy(url) {
		url = data["confirmation_url"]
	}
	if !truthy(url) {
		confirmation, _ := data["confirmation"].(map[string]any)
		url = confirmation["confirmation_url"]
	}
	s := textValue(url)
	return strings.HasPrefix(s, "https://") && strings.IndexFunc(s, pythonSpace) < 0
}
