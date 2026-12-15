def main() -> None:
    """The command line; imported on use, so serving does not need the harvest dependencies."""
    from .cli import main as run

    run()


__all__ = ["main"]
