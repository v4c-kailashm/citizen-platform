"""Usage: python run_checks.py <asset_folder>   (exit code 1 when a blocking check fails)"""
import sys
from checks.engine import run_all, report

ctx, results = run_all(sys.argv[1])
text, errors = report(ctx, results)
print(text)
sys.exit(1 if errors else 0)
