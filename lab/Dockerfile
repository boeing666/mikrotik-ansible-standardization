# Сервис стенда: начальная настройка, сборщик данных с узлов, анимация и сценарии отказов
FROM python:3.13-alpine
RUN pip install --no-cache-dir librouteros==3.4.1 aiohttp==3.12.15 docker==7.1.0
WORKDIR /lab
COPY *.py ./
COPY static ./static
ENV PYTHONUNBUFFERED=1
CMD ["python", "server.py"]
