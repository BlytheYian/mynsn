FROM python:3.8-slim@sha256:1d52838af602b4b5a831beb13a0e4d073280665ea7be7f69ce2382f29c5a613f
RUN pip install --no-cache-dir click==7.0 attrs==19.3.0 appdirs==1.4.3 toml==0.10.0 typed-ast==1.4.0
