from flask import Flask

app = Flask(__name__)
ORDERS = "sandbox_accounting.x.orders"
DB_PASSWORD = "hunter2hunter2"
VENDORS = "gold.accounting.dim_vendor"


@app.route("/")
def index():
    return "Vendor disputes"
