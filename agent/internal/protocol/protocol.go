// Package protocol holds the edge wire-protocol version this agent speaks.
// Every call to the backend carries it as the X-Nightwatch-Protocol header;
// the backend accepts its own version and the one before it, and answers
// 426 (WebSocket close 4426) to anything else. Keep in step with
// backend/app/core/edge_protocol.py PROTOCOL_VERSION.
package protocol

const (
	Header  = "X-Nightwatch-Protocol"
	Version = "1"
)
