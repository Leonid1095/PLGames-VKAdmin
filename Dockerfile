FROM python:3.12-slim

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app

WORKDIR /app

# Install python dependencies
COPY requirements.lock /app/
RUN pip install --no-cache-dir -r requirements.lock

# Copy project
COPY core core
COPY database database
COPY web web
COPY handlers handlers
COPY tasks tasks
COPY main.py ./

EXPOSE 8000

# Command to run the web server
CMD ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
