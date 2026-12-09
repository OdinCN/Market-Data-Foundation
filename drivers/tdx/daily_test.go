package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"io"
	"math"
	"net"
	"strings"
	"sync"
	"testing"

	"github.com/injoyai/tdx/protocol"
)

func TestDailyCapabilityBounds(t *testing.T) {
	r := dailyRequest{ID: strings.Repeat("a", 32), Operation: "GetKline", Market: 2, Code: "920002", Count: 800}
	if !r.valid() {
		t.Fatal("BJ daily request rejected")
	}
	for _, mutate := range []func(*dailyRequest){
		func(r *dailyRequest) { r.Market = 3 },
		func(r *dailyRequest) { r.Code = "000001" },
		func(r *dailyRequest) { r.Count = 801 },
		func(r *dailyRequest) { r.Count = 0 },
		func(r *dailyRequest) { r.Start = 65536 },
		func(r *dailyRequest) { r.Start = -1 },
		func(r *dailyRequest) { r.Operation = "GetQuote" },
		func(r *dailyRequest) { r.ID = "unbound" },
	} {
		bad := r
		mutate(&bad)
		if bad.valid() {
			t.Fatalf("out-of-capability request accepted: %+v", bad)
		}
	}
	r = dailyRequest{ID: r.ID, Operation: "GetBJDirectory", Market: 2}
	if !r.valid() {
		t.Fatal("BJ file directory rejected")
	}
	r.Operation = "GetCode"
	r.Count = 1000
	if r.valid() {
		t.Fatal("BJ incorrectly routed to SH/SZ directory")
	}
}

func TestDailyWireCaptureAndConcurrentSnapshots(t *testing.T) {
	a, b := net.Pipe()
	defer a.Close()
	defer b.Close()
	c := &dailyConn{Conn: a}
	done := make(chan error, 1)
	go func() {
		wire := make([]byte, 7)
		_, err := io.ReadFull(b, wire)
		if err == nil && !bytes.Equal(wire, []byte("request")) {
			err = io.ErrUnexpectedEOF
		}
		if err == nil {
			_, err = b.Write([]byte("response"))
		}
		done <- err
	}()
	if _, err := c.Write([]byte("request")); err != nil {
		t.Fatal(err)
	}
	if _, err := io.ReadFull(c, make([]byte, 8)); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	sent, received, overflow := c.snapshot()
	if string(sent) != "request" || string(received) != "response" || overflow {
		t.Fatal("wire evidence changed")
	}
	var wg sync.WaitGroup
	for i := 0; i < 3; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for n := 0; n < 100; n++ {
				c.record(&c.sent, []byte{1})
				c.snapshot()
				c.reset()
			}
		}()
	}
	wg.Wait()
	// A snapshot owns its bytes even after the following request resets buffers.
	if string(sent) != "request" || string(received) != "response" {
		t.Fatal("prior request evidence was overwritten")
	}
}

func TestGetGbbqStockMarketsAndWire(t *testing.T) {
	for _, test := range []struct {
		market int
		code   string
	}{
		{0, "000001"},
		{1, "600519"},
		{2, "920656"},
		{2, "870656"},
	} {
		t.Run(test.code, func(t *testing.T) {
			r := dailyRequest{ID: strings.Repeat("a", 32), Operation: "GetGbbq", Market: test.market, Code: test.code}
			if !r.valid() {
				t.Fatal("valid per-stock request rejected")
			}
			frame, err := protocol.MGbbq.Frame(protocol.Exchange(r.Market).String() + r.Code)
			if err != nil {
				t.Fatal(err)
			}
			want := append([]byte{12, 0, 0, 0, 0, 1, 11, 0, 11, 0, 15, 0, 1, 0, byte(test.market)}, test.code...)
			if got := frame.Bytes(); !bytes.Equal(got, want) {
				t.Fatalf("stock market, request type or code changed: %x", got)
			}
		})
	}
	for _, request := range []dailyRequest{
		{Operation: "GetGbbq", Market: 1, Code: "000001"},
		{Operation: "GetGbbq", Market: 0, Code: "399006"},
		{Operation: "GetGbbq", Market: 1, Code: "510300"},
		{Operation: "GetGbbq", Market: 2, Code: "920656", Start: 1},
		{Operation: "GetGbbq", Market: 2, Code: "920656", Count: 1},
		{Operation: "GetGbbqAll", Market: 2, Code: "920656"},
	} {
		request.ID = strings.Repeat("a", 32)
		if request.valid() {
			t.Fatalf("unsupported request accepted: %+v", request)
		}
	}
}

func TestGetGbbqDecodeDistinguishesEmptyAndNativePrecision(t *testing.T) {
	prefix := make([]byte, 11)
	empty, err := protocol.MGbbq.Decode(prefix)
	if err != nil {
		t.Fatal(err)
	}
	encoded, err := json.Marshal(empty)
	if err != nil || string(encoded) != `{"Count":0,"List":[]}` {
		t.Fatalf("empty successful response: %s, %v", encoded, err)
	}

	// Invented Category 1 wire data, with a binary32 value that isn't exact
	// in decimal. This exercises the pinned SDK decoder, including BJ identity.
	prefix[9] = 1
	record := make([]byte, 29)
	record[0] = 2
	copy(record[1:7], "920656")
	binary.LittleEndian.PutUint32(record[8:12], 20260610)
	record[12] = 1
	binary.LittleEndian.PutUint32(record[13:17], math.Float32bits(3.6))
	decoded, err := protocol.MGbbq.Decode(append(prefix, record...))
	if err != nil || decoded.Count != 1 || len(decoded.List) != 1 {
		t.Fatalf("known wire shape rejected: %+v, %v", decoded, err)
	}
	row := decoded.List[0]
	if row.Code != "bj920656" || row.Time.Format("2006-01-02") != "2026-06-10" || row.Category != 1 || row.C1 != float64(float32(3.6)) {
		t.Fatalf("native event decode changed: %+v", row)
	}
	encoded, err = json.Marshal(decoded)
	if err != nil || !bytes.Contains(encoded, []byte(`"C1":3.5999999046325684`)) {
		t.Fatalf("decoded precision lost: %s, %v", encoded, err)
	}
}
