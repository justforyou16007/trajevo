"""Small stateful MCP HTTP fixture; its data stays in the private sidecar."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

state = Path('/state/db.json')
state.write_text(json.dumps({'amber-17': 10, 'jade-42': 8}))


class Handler(BaseHTTPRequestHandler):
    def send(self, status, value=None):
        body = json.dumps(value).encode() if value is not None else b''
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.send(200 if self.path == '/health' else 405, {'ready': True})

    def do_DELETE(self):
        self.send(200)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if 'id' not in request:
            self.send(202)
            return
        method, params = request['method'], request.get('params', {})
        if method == 'initialize':
            result = {'protocolVersion': params.get('protocolVersion', '2025-03-26'),
                      'capabilities': {'tools': {}}, 'serverInfo': {'name': 'inventory', 'version': '1'}}
        elif method == 'tools/list':
            result = {'tools': [
                {'name': 'lookup_stock', 'description': 'Read current inventory quantity',
                 'inputSchema': {'type': 'object', 'properties': {'sku': {'type': 'string'}}, 'required': ['sku']}},
                {'name': 'set_stock', 'description': 'Set inventory quantity',
                 'inputSchema': {'type': 'object', 'properties': {'sku': {'type': 'string'}, 'quantity': {'type': 'integer', 'minimum': 0}}, 'required': ['sku', 'quantity']}}]}
        elif method == 'tools/call':
            data = json.loads(state.read_text())
            arguments = params['arguments']
            sku = arguments['sku']
            if params['name'] == 'set_stock':
                quantity = arguments['quantity']
                if not isinstance(quantity, int) or quantity < 0:
                    raise ValueError('invalid quantity')
                data[sku] = quantity
                state.write_text(json.dumps(data))
            result = {'content': [{'type': 'text', 'text': json.dumps({'sku': sku, 'quantity': data[sku]})}], 'isError': False}
        elif method == 'ping':
            result = {}
        else:
            self.send(200, {'jsonrpc': '2.0', 'id': request['id'], 'error': {'code': -32601, 'message': 'unknown method'}})
            return
        self.send(200, {'jsonrpc': '2.0', 'id': request['id'], 'result': result})


ThreadingHTTPServer(('0.0.0.0', 8080), Handler).serve_forever()
