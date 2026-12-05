package main

import (
	"bytes"
	"compress/zlib"
	"encoding/binary"
	"errors"
	"math"
	"testing"
	"time"

	"github.com/injoyai/tdx/protocol"
)

type memoryConnection struct {
	*bytes.Reader
	writes     [][]byte
	shortQuote bool
}

func (c *memoryConnection) Write(frame []byte) (int, error) {
	c.writes = append(c.writes, bytes.Clone(frame))
	if c.shortQuote && len(c.writes) == 2 {
		return 1, errors.New("short quote write")
	}
	return len(frame), nil
}

func providerFrame(id uint32, kind uint16, body []byte, compress bool) []byte {
	payload := body
	if compress {
		var output bytes.Buffer
		encoder := zlib.NewWriter(&output)
		encoder.Write(body)
		encoder.Close()
		payload = output.Bytes()
	}
	wire := make([]byte, 16, 16+len(payload))
	copy(wire, []byte{0xb1, 0xcb, 0x74, 0x00, 0x1c})
	binary.LittleEndian.PutUint32(wire[5:], id)
	binary.LittleEndian.PutUint16(wire[10:], kind)
	binary.LittleEndian.PutUint16(wire[12:], uint16(len(payload)))
	binary.LittleEndian.PutUint16(wire[14:], uint16(len(body)))
	return append(wire, payload...)
}

func TestSingleETFWeekRequestAndNativeProjection(t *testing.T) {
	previous := time.Local
	time.Local = time.FixedZone("Asia/Shanghai", 8*60*60)
	t.Cleanup(func() { time.Local = previous })

	// One Type5 row of deltas, 12 lots and 25.5 CNY as native float32 words.
	body := binary.LittleEndian.AppendUint16(nil, 1)
	body = binary.LittleEndian.AppendUint32(body, 20261123)
	body = append(body, 10, 1, 3, 0x41)
	body = binary.LittleEndian.AppendUint32(body, math.Float32bits(12))
	body = binary.LittleEndian.AppendUint32(body, math.Float32bits(25.5))
	setup := providerFrame(0, protocol.TypeConnect, nil, false)
	source := providerFrame(1, protocol.TypeKline, body, true)
	connection := &memoryConnection{Reader: bytes.NewReader(append(bytes.Clone(setup), source...))}
	reply := outcome{Code: "sh510300", CountComplete: true}
	exchange(connection, &reply)
	if !reply.Success || reply.Requests != 1 || !reply.CountComplete || len(connection.writes) != 2 {
		t.Fatalf("unexpected exchange result: %+v", reply)
	}
	quote := connection.writes[1]
	if binary.LittleEndian.Uint16(quote[10:12]) != protocol.TypeKline ||
		quote[12] != 1 || string(quote[14:20]) != "510300" ||
		quote[20] != protocol.TypeKlineWeek ||
		binary.LittleEndian.Uint16(quote[24:26]) != 0 ||
		binary.LittleEndian.Uint16(quote[26:28]) != pageCount ||
		!bytes.Equal(reply.RequestWire, quote) ||
		!bytes.Equal(reply.ResponseWire, append(bytes.Clone(setup), source...)) {
		t.Fatal("wrong Type5 request identity or retained wire")
	}
	if reply.RequestedAt == nil || reply.ReceivedAt == nil || reply.ReceivedAt.Before(*reply.RequestedAt) {
		t.Fatal("source receipt clock missing or out of order")
	}
	if reply.Projection.Count != 1 || len(reply.Projection.List) != 1 {
		t.Fatal("expected a single decoded source row")
	}
	row := reply.Projection.List[0]
	if row.Open != 10 || row.Close != 11 || row.High != 13 || row.Low != 9 ||
		row.Volume != 12 || row.Amount != 25500 ||
		row.Time.Format(time.RFC3339) != "2026-11-23T15:00:00+08:00" {
		t.Fatalf("wrong native projection: %+v", row)
	}
}

func TestRequestCountAfterSourceFailure(t *testing.T) {
	for _, example := range []struct {
		label      string
		shortQuote bool
		requests   int
		complete   bool
	}{
		{"complete send then absent reply", false, 1, true},
		{"partial write", true, 0, false},
	} {
		t.Run(example.label, func(t *testing.T) {
			connection := &memoryConnection{Reader: bytes.NewReader(nil), shortQuote: example.shortQuote}
			reply := outcome{Code: "sz159000", CountComplete: true}
			exchange(connection, &reply)
			if reply.Success || reply.Classification != "quote_failed" ||
				reply.Requests != example.requests || reply.CountComplete != example.complete ||
				len(connection.writes) != 2 {
				t.Fatalf("failure coverage changed: %+v", reply)
			}
		})
	}
}

func TestMalformedQuoteHasNoProjection(t *testing.T) {
	for _, body := range [][]byte{{9, 0}, {1, 0}, {1, 0, 0, 0, 0, 0, 255}} {
		wire := providerFrame(1, protocol.TypeKline, body, false)
		if projection, err := decodeQuote(wire, "sh510300"); err == nil || projection != nil {
			t.Fatal("malformed response became an observation")
		}
	}
}

func TestInputFrameRequiresOneExplicitRequest(t *testing.T) {
	frame := func(body string) []byte {
		payload := binary.BigEndian.AppendUint32([]byte{'C'}, uint32(len(body)))
		return append(payload, body...)
	}
	valid := frame(`{"endpoint":"127.0.0.1:7709","timeout_seconds":5,"market":0,"instrument":"159000"}`)
	cfg, endpoint, err := readConfig(bytes.NewReader(valid))
	if err != nil || *cfg.Market != 0 || endpoint.Port() != 7709 {
		t.Fatalf("explicit configured literal rejected: %v", err)
	}
	for _, input := range [][]byte{
		append(bytes.Clone(valid), 'x'),
		frame(`{"endpoint":"example.invalid:7709","timeout_seconds":5,"market":0,"instrument":"159000"}`),
		frame(`{"endpoint":"127.0.0.1:7709","timeout_seconds":16,"market":0,"instrument":"159000"}`),
		frame(`{"endpoint":"127.0.0.1:7709","timeout_seconds":5,"market":2,"instrument":"159000"}`),
		frame(`{"endpoint":"127.0.0.1:7709","timeout_seconds":5,"market":0,"instrument":"159000","count":100}`),
	} {
		if _, _, err := readConfig(bytes.NewReader(input)); err == nil {
			t.Fatal("unbounded or malformed driver request accepted")
		}
	}
}
