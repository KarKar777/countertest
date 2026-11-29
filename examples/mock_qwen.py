"""Loopback fixture for the synthetic archive."""
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json


class Mock(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if (self.path != '/v1/chat/completions'
                or self.headers.get('Authorization') != 'Bearer mock'
                or request.get('model') != 'Qwen/Qwen3-Coder-Next'):
            self.send_error(400)
            return
        prompt = json.loads(request['messages'][1]['content'])
        if not prompt['statement'].startswith('На входе одно целое n от 1 до 10.'):
            self.send_error(400, 'Synthetic archive required')
            return
        result = {'input': '2\n', 'hypothesis': 'n = 2 допустимо; 2*n = 4, но n+1 = 3.'}
        if prompt.get('response_format') == 'generator':
            result = {'hypotheses': ['На n = 2 удвоение отличается от прибавления единицы.'],
                      'selected': 1, 'hypothesis': result['hypothesis'], 'generator': 'print(2)'}
        body = json.dumps({'choices': [{'message': {'content': json.dumps(result)}}]}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    with HTTPServer(('127.0.0.1', args.port), Mock) as server:
        print(server.server_port, flush=True)
        server.serve_forever()
