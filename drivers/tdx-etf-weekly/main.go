package main

import (
	"bytes"
	"compress/zlib"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"regexp"
	"time"

	"github.com/injoyai/tdx/protocol"
)

// The offline build uses only the pinned, derived SDK.
var release = "injoyai/tdx v1.0.0@2a9000681f5a9896ea98e4de8bc4904f1dce78ba+mdf-wait-preregister-r1+etf-native-weekly-r1"

const (
	pageCount = 8
	maxInput  = 4096
	maxBody   = 8192
	maxOutput = 65536
)

var instrumentCode = regexp.MustCompile(`^[0-9]{6}$`)

type config struct {
	Endpoint   string `json:"endpoint"`
	Timeout    int    `json:"timeout_seconds"`
	Market     *int   `json:"market"`
	Instrument string `json:"instrument"`
}

type outcome struct {
	Classification string              `json:"classification"`
	SDKRelease     string              `json:"sdk_release"`
	Operation      string              `json:"operation"`
	Period         uint8               `json:"period"`
	Market         int                 `json:"market"`
	Code           string              `json:"code"`
	Start          int                 `json:"start"`
	Count          int                 `json:"count"`
	Success        bool                `json:"success"`
	RequestedAt    *time.Time          `json:"requested_at,omitempty"`
	ReceivedAt     *time.Time          `json:"received_at,omitempty"`
	RequestWire    []byte              `json:"request_wire,omitempty"`
	ResponseWire   []byte              `json:"response_wire,omitempty"`
	Projection     *protocol.KlineResp `json:"source_projection,omitempty"`
	Requests       int                 `json:"provider_requests"`
	CountComplete  bool                `json:"provider_requests_complete"`
}

func readConfig(r io.Reader) (config, netip.AddrPort, error) {
	var cfg config
	raw, err := io.ReadAll(io.LimitReader(r, 6+maxInput))
	if err != nil || len(raw) < 6 || len(raw) > 5+maxInput ||
		raw[0] != 'C' || uint32(len(raw)-5) != binary.BigEndian.Uint32(raw[1:5]) {
		return cfg, netip.AddrPort{}, errors.New("invalid IPC frame")
	}
	decoder := json.NewDecoder(bytes.NewReader(raw[5:]))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&cfg); err != nil {
		return cfg, netip.AddrPort{}, errors.New("invalid request")
	}
	if decoder.Decode(new(any)) != io.EOF {
		return cfg, netip.AddrPort{}, errors.New("unexpected JSON suffix")
	}
	endpoint, err := netip.ParseAddrPort(cfg.Endpoint)
	if err != nil || endpoint.Port() == 0 || cfg.Market == nil ||
		(*cfg.Market != 0 && *cfg.Market != 1) || !instrumentCode.MatchString(cfg.Instrument) ||
		cfg.Timeout < 1 || cfg.Timeout > 15 {
		return cfg, netip.AddrPort{}, errors.New("invalid request")
	}
	return cfg, endpoint, nil
}

func writeOutcome(w io.Writer, reply outcome) error {
	body, err := json.Marshal(reply)
	if err != nil || len(body) > maxOutput {
		return errors.New("invalid IPC output")
	}
	header := make([]byte, 5, 5+len(body))
	header[0] = 'D'
	binary.BigEndian.PutUint32(header[1:], uint32(len(body)))
	_, err = w.Write(append(header, body...))
	return err
}

func readResponse(connection io.Reader) ([]byte, error) {
	header := make([]byte, 16)
	if _, err := io.ReadFull(connection, header); err != nil {
		return nil, err
	}
	compressed := int(binary.LittleEndian.Uint16(header[12:14]))
	plain := int(binary.LittleEndian.Uint16(header[14:16]))
	if !bytes.Equal(header[:4], []byte{0xb1, 0xcb, 0x74, 0x00}) ||
		header[4]&0x10 == 0 || compressed > maxBody || plain > maxBody {
		return nil, errors.New("invalid response header")
	}
	wire := make([]byte, 16+compressed)
	copy(wire, header)
	_, err := io.ReadFull(connection, wire[16:])
	return wire, err
}

func responseBody(wire []byte) ([]byte, error) {
	body := wire[16:]
	plain := int(binary.LittleEndian.Uint16(wire[14:16]))
	if len(body) == plain {
		return body, nil
	}
	compressed := bytes.NewReader(body)
	reader, err := zlib.NewReader(compressed)
	if err != nil {
		return nil, err
	}
	defer reader.Close()
	body, err = io.ReadAll(io.LimitReader(reader, int64(plain)+1))
	if err != nil || len(body) != plain || compressed.Len() != 0 {
		return nil, errors.New("invalid response compression")
	}
	return body, nil
}

func decodeQuote(wire []byte, code string) (projection *protocol.KlineResp, err error) {
	// The pinned SDK decoder assumes complete deltas and tails inside the frame.
	// Treat a truncated body as a failed observation and return no source values.
	defer func() {
		if recover() != nil {
			projection, err = nil, errors.New("truncated quote")
		}
	}()
	body, err := responseBody(wire)
	if err != nil || len(body) < 2 || binary.LittleEndian.Uint16(body) > pageCount {
		return nil, errors.New("invalid quote body")
	}
	return protocol.MKline.Decode(body, protocol.KlineCache{
		Type: protocol.TypeKlineWeek, Kind: protocol.KindStock, Code: code,
	})
}

func exchange(connection io.ReadWriter, reply *outcome) {
	connect := protocol.MConnect.Frame()
	query, err := protocol.MKline.Frame(protocol.TypeKlineWeek, reply.Code, 0, pageCount)
	if err != nil {
		return
	}
	// The handshake uses ID zero. One quote on this fresh connection uses ID one.
	query.MsgID = 1
	if frame := connect.Bytes(); !writeFull(connection, frame) {
		return
	}
	reply.Classification = "quote_failed"
	quote := query.Bytes()
	requested := time.Now().UTC()
	reply.RequestedAt = &requested
	written, err := connection.Write(quote)
	if written != len(quote) {
		// No complete quote frame reached the socket. A partial write makes the
		// provider tally uncertain; the driver never retries it.
		reply.CountComplete = written == 0
		return
	}
	reply.Requests = 1
	reply.RequestWire = quote
	if err != nil {
		return
	}

	frame, err := readResponse(connection)
	if err != nil {
		return
	}
	// The provider can deliver the setup response before the quote response.
	if isResponse(frame, connect) {
		reply.ResponseWire = frame
		frame, err = readResponse(connection)
		if err != nil {
			return
		}
	}
	received := time.Now().UTC()
	reply.ReceivedAt = &received
	reply.ResponseWire = append(reply.ResponseWire, frame...)
	if !isResponse(frame, query) {
		return
	}
	projection, err := decodeQuote(frame, reply.Code)
	if err != nil {
		return
	}
	reply.Classification = "retained_raw"
	reply.Success = true
	reply.Projection = projection
}

func isResponse(wire []byte, request *protocol.Frame) bool {
	return binary.LittleEndian.Uint32(wire[5:9]) == request.MsgID &&
		binary.LittleEndian.Uint16(wire[10:12]) == request.Type
}

func writeFull(w io.Writer, frame []byte) bool {
	n, err := w.Write(frame)
	return err == nil && n == len(frame)
}

func query(cfg config, endpoint netip.AddrPort) outcome {
	market := *cfg.Market
	reply := outcome{
		Classification: "connection_failed",
		SDKRelease:     release,
		Operation:      "GetKline",
		Period:         protocol.TypeKlineWeek,
		Market:         market,
		Code:           [2]string{"sz", "sh"}[market] + cfg.Instrument,
		Count:          pageCount,
		CountComplete:  true,
	}
	deadline := time.Now().Add(time.Duration(cfg.Timeout) * time.Second)
	dialer := net.Dialer{Deadline: deadline}
	connection, err := dialer.Dial("tcp", endpoint.String())
	if err != nil {
		return reply
	}
	defer connection.Close()
	if err := connection.SetDeadline(deadline); err == nil {
		exchange(connection, &reply)
	}
	return reply
}

func main() {
	if len(os.Args) != 2 {
		os.Exit(2)
	}
	switch os.Args[1] {
	case "--version":
		fmt.Println(release)
	case "--etf-weekly-live":
		// SDK quote dates are exchange-local. Capture timestamps stay UTC.
		time.Local = time.FixedZone("Asia/Shanghai", 8*60*60)
		cfg, endpoint, err := readConfig(os.Stdin)
		if err != nil {
			if writeOutcome(os.Stdout, outcome{
				Classification: "request_invalid", SDKRelease: release, CountComplete: true,
			}) != nil {
				os.Exit(1)
			}
			return
		}
		if writeOutcome(os.Stdout, query(cfg, endpoint)) != nil {
			os.Exit(1)
		}
	default:
		os.Exit(2)
	}
}
