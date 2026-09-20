FROM python@sha256:b53f496ca43e5af6994f8e316cf03af31050bf7944e0e4a308ad86c001cf028b

RUN pip install --no-cache-dir requests==2.23.0 Pygments==2.6.1
