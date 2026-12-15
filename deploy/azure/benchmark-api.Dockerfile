# Test-only image. The accepted production image excludes api/tests and keeps hosted activation closed.
# Build only in a disposable local harness; never publish or deploy this image.
FROM udyogsaathi-api:local
USER root
COPY --chown=root:root api/tests/__init__.py api/tests/hosted_test_server.py /app/api/tests/
USER app
CMD ["uvicorn", "api.tests.hosted_test_server:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--timeout-graceful-shutdown", "20", "--no-server-header"]
