FROM python:3.12-bookworm@sha256:5560e9ab8709f459489e5b8aa696eda8a07ef821e14bb122be62d91234bfa98b
RUN pip install --no-cache-dir "harbor-rewardkit==0.2.3"
RUN mkdir -p /logs/agent /logs/verifier /logs/artifacts /tests /app
COPY . /tests/
RUN chmod +x /tests/test.sh
WORKDIR /tests
