FROM python:3.12-slim

COPY proxy.py /app/proxy.py
# Non-root reader: context file modes are not guaranteed, so pin it.
RUN chmod 0644 /app/proxy.py

RUN useradd -m -u 1000 egress
USER egress

EXPOSE 3128
CMD ["python", "-u", "/app/proxy.py"]
