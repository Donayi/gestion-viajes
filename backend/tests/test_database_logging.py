import logging

from sqlalchemy import text

from app.db.database import _create_engine, engine


def test_engine_hides_bound_parameters_even_when_info_logging_is_enabled(caplog):
    assert engine.echo is False
    assert engine.hide_parameters is True

    sentinel = "SEC01_SYNTHETIC_BOUND_VALUE"
    test_engine = _create_engine("sqlite:///:memory:")
    try:
        with caplog.at_level(logging.INFO, logger="sqlalchemy.engine.Engine"):
            with test_engine.connect() as connection:
                result = connection.scalar(text("SELECT length(:value)"), {"value": sentinel})
                assert result == len(sentinel)

        assert "SELECT length(" in caplog.text
        assert sentinel not in caplog.text
    finally:
        test_engine.dispose()
