import os
from flask import Flask, jsonify

app = Flask(__name__)
WAREHOUSE_ID = os.environ["DATABRICKS_WAREHOUSE_ID"]      # injected from the app resource


@app.route("/health")
def health():
    return jsonify(status="ok")


@app.route("/")
def index():
    return "Vendor disputes"
