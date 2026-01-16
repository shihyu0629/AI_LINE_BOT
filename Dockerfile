FROM python:3.11-slim

# Install dependencies
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source code
COPY . .

# Run the web service using Gunicorn (Standard for production)
CMD exec gunicorn --bind :$PORT --workers 1 --threads 8 --timeout 0 main:app