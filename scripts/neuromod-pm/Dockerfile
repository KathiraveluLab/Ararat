FROM python:3.12-slim
RUN useradd -m -u 1001 appuser
WORKDIR /home/appuser
COPY plant_model.py .
RUN chown -R appuser:appuser /home/appuser
USER appuser
ENTRYPOINT ["python3", "/home/appuser/plant_model.py"]
