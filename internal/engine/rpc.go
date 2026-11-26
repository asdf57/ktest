package engine

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"sync"
)

// JSON-RPC 2.0, one JSON object per line, over a unix socket. Each SDK thread
// uses its own connection; each connection is served by its own goroutine, so a
// long call (a reboot) never blocks a short one (an exec) from another thread.

type rpcRequest struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id"`
	Method  string          `json:"method"`
	Params  json.RawMessage `json:"params"`
}

type rpcResponse struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id"`
	Result  any             `json:"result,omitempty"`
	Error   *RPCError       `json:"error,omitempty"`
}

// RPCError is returned to the SDK, which raises it as an exception of the matching class.
type RPCError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
	Data    any    `json:"data,omitempty"`
}

func (e *RPCError) Error() string {
	return e.Message
}

// Error codes beyond the JSON-RPC reserved range.
const (
	codeMethod    = -32601
	codeParams    = -32602
	codeFailed    = 1 // the operation failed (ssh error, API error, ...)
	codeGuard     = 2 // refused by a guard
	codeCancelled = 3 // the run is being stopped
)

type handler func(ctx context.Context, params json.RawMessage) (any, error)

type rpcServer struct {
	listener net.Listener
	methods  map[string]handler
	ctx      context.Context
	wg       sync.WaitGroup
}

func newRPCServer(ctx context.Context, socket string, methods map[string]handler) (*rpcServer, error) {
	l, err := net.Listen("unix", socket)
	if err != nil {
		return nil, err
	}
	return &rpcServer{listener: l, methods: methods, ctx: ctx}, nil
}

func (s *rpcServer) serve() {
	for {
		conn, err := s.listener.Accept()
		if err != nil {
			return
		}
		s.wg.Add(1)
		go func() {
			defer s.wg.Done()
			s.handle(conn)
		}()
	}
}

func (s *rpcServer) close() {
	s.listener.Close()
}

func (s *rpcServer) handle(conn net.Conn) {
	defer conn.Close()
	reader := bufio.NewReaderSize(conn, 1024*1024)
	encoder := json.NewEncoder(conn)
	for {
		line, err := reader.ReadBytes('\n')
		if err != nil {
			return
		}
		var req rpcRequest
		resp := rpcResponse{JSONRPC: "2.0"}
		if err := json.Unmarshal(line, &req); err != nil {
			resp.Error = &RPCError{Code: -32700, Message: "parse error: " + err.Error()}
			encoder.Encode(resp)
			continue
		}
		resp.ID = req.ID
		resp.Result, resp.Error = s.call(req)
		if err := encoder.Encode(resp); err != nil {
			return
		}
	}
}

func (s *rpcServer) call(req rpcRequest) (any, *RPCError) {
	h, ok := s.methods[req.Method]
	if !ok {
		return nil, &RPCError{Code: codeMethod, Message: "unknown method " + req.Method}
	}
	if s.ctx.Err() != nil {
		return nil, &RPCError{Code: codeCancelled, Message: "the run is being stopped"}
	}
	result, err := h(s.ctx, req.Params)
	if err == nil {
		if result == nil {
			result = map[string]any{}
		}
		return result, nil
	}
	var rpcErr *RPCError
	if errors.As(err, &rpcErr) {
		return nil, rpcErr
	}
	if s.ctx.Err() != nil {
		return nil, &RPCError{Code: codeCancelled, Message: "the run is being stopped: " + err.Error()}
	}
	return nil, &RPCError{Code: codeFailed, Message: err.Error()}
}

// decode unmarshals params into v, rejecting unknown fields so SDK/engine
// mismatches fail loudly.
func decode(params json.RawMessage, v any) error {
	if len(params) == 0 {
		params = []byte("{}")
	}
	d := json.NewDecoder(bytes.NewReader(params))
	d.DisallowUnknownFields()
	d.UseNumber()
	if err := d.Decode(v); err != nil {
		return &RPCError{Code: codeParams, Message: fmt.Sprintf("bad params: %v", err)}
	}
	return nil
}
