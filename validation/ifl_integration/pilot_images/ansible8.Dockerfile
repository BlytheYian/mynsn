FROM python:3.6-slim@sha256:2cfebc27956e6a55f78606864d91fe527696f9e32a724e6f9702b5f9602d0474
RUN pip install --no-cache-dir pytest==3.10.1 mock==4.0.2 PyYAML==5.3.1 six==1.14.0 Jinja2==2.11.3 MarkupSafe==1.1.1
