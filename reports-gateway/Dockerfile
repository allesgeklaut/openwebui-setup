FROM python:3.12-slim

COPY forward.py /app/forward.py
RUN chmod 0644 /app/forward.py

RUN useradd -m -u 1000 gateway
USER gateway

EXPOSE 8300
CMD ["python", "-u", "/app/forward.py"]
