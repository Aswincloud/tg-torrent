# Use a lightweight Python image
FROM python:3.11-slim@sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535

# Show log lines (startup warnings, login errors) immediately instead of buffering them
ENV PYTHONUNBUFFERED=1

# Set the working directory
WORKDIR /app

# Copy the dependencies file
COPY requirements.txt .

# Install dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Run as an unprivileged user. It owns /app because the bot writes its
# Telegram session file and temporary downloads there.
RUN useradd --create-home --uid 10001 app && chown app:app /app

# Copy the bot script (see .dockerignore for what is left out)
COPY --chown=app:app . .

USER app

# Port of the health-check HTTP server started by bot.py
EXPOSE 8000

# Command to run the bot
CMD ["python", "bot.py"]
