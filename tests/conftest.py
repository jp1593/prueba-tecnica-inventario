def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "db: requiere el postgres del docker-compose con DDL y dimensiones cargadas",
    )
