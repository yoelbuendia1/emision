# Use the official Python base image
FROM python:3.12-slim

# Set the working directory inside the container
WORKDIR /dovela_emision_api

# Install the Python dependencies
COPY requirements.txt /dovela_emision_api/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY . /dovela_emision_api

# Expose the port the app runs on
EXPOSE 8098

CMD ["uvicorn", "main:app", "--reload", "--port=8098", "--host=0.0.0.0", "--proxy-headers"]
