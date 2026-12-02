# Step 8.1: stand-in SOC webhook; prints one line per alert with the path it arrived on
import http.server, json


class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        for a in body["alerts"]:
            print(json.dumps({"team_path": self.path, "status": a["status"],
                              "alert": a["labels"].get("alertname"),
                              "customer": a["labels"].get("customer", "-"),
                              "summary": a["annotations"].get("summary")}), flush=True)
        self.send_response(200)
        self.end_headers()


http.server.HTTPServer(("", 8080), H).serve_forever()
