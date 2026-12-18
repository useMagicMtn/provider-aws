FROM python:3.13-slim
RUN pip install --no-cache-dir "boto3>=1.43.111,<1.44"
RUN useradd --create-home --uid 1000 sandbox && mkdir /workspace && chown sandbox:sandbox /workspace
COPY agent.py /opt/magicmtn-agent.py
USER sandbox
WORKDIR /workspace
EXPOSE 8080
CMD ["python3", "/opt/magicmtn-agent.py"]
