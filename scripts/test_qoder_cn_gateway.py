import http.client
from http.server import HTTPServer
import json
import threading
import unittest

from qoder_cn_gateway import Gateway, MODEL, parse_reply


def wire(blocks, reason="end_turn"):
    return "\n".join(map(json.dumps, [
        {"type": "assistant", "message": {"model": "provider-id", "content": blocks,
                                           "stop_reason": reason}},
        {"type": "result", "subtype": "success", "total_credits": 0.1},
    ]))


class GatewayTests(unittest.TestCase):
    def test_reply_preserves_reported_id_and_length(self):
        reply, finish, info = parse_reply(wire([{"type": "text", "text": "sample"}], "max_tokens"))
        self.assertEqual((reply, finish), ("sample", "length"))
        self.assertEqual(info, {"requested_model": MODEL, "reported_model": "provider-id",
                                "total_credits": 0.1})

    def test_actual_tool_blocks_cannot_be_silently_converted(self):
        with self.assertRaisesRegex(ValueError, "tool_output"):
            parse_reply(wire([{"type": "tool_use", "name": "fake"}]))

    def test_http_auth_and_one_shot(self):
        with HTTPServer(("127.0.0.1", 0), Gateway) as server:
            calls = []
            server.auth = b"Bearer test-key"
            server.remaining = 1

            def query(prompt):
                calls.append(prompt)
                return parse_reply(wire([{"type": "text", "text": "sample"}]))

            server.query = query
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                def post(data, auth="Bearer test-key"):
                    connection = http.client.HTTPConnection(*server.server_address, timeout=5)
                    try:
                        connection.request("POST", "/v1/chat/completions",
                                           json.dumps(data), {"Authorization": auth})
                        response = connection.getresponse()
                        return response.status, json.loads(response.read())
                    finally:
                        connection.close()

                request = {"model": MODEL, "messages": [{"role": "user", "content": "fixture"}]}
                self.assertEqual(post(request, "invalid")[0], 401)
                self.assertEqual(post({**request, "tools": []})[0], 400)
                self.assertEqual(post({**request, "stream": True})[0], 400)
                status, result = post(request)
                self.assertEqual(status, 200)
                self.assertEqual(result["choices"][0]["message"]["content"], "sample")
                self.assertEqual(post(request)[0], 429)
                self.assertEqual(calls, ["fixture"])
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
