"""Gunicorn entry point for the App Service Python runtime."""

from flask import Flask, abort, jsonify, redirect, request, send_file

from . import server

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = server.MAX_UPLOAD_BYTES


@app.route("/api/<path:endpoint>", methods=["GET", "POST"])
def api(endpoint: str):
    result, status = server.handle_api(
        "/api/" + endpoint.rstrip("/"),
        manifest_path=request.args.get("manifest_path", ""),
        body=request.get_data() if request.method == "POST" else None,
        content_type=request.mimetype,
    )
    response = jsonify(result)
    response.cache_control.no_store = True
    return response, status


@app.get("/")
@app.get("/<path:relative>")
def asset(relative: str = ""):
    if relative in server.EDITOR_DIRS:
        target = "/" + relative + "/"
        if request.query_string:
            target += "?" + request.query_string.decode("latin-1")
        return redirect(target)
    path = server.public_file(relative)
    if path is None:
        abort(404)
    return send_file(path, conditional=True)
