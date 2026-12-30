"""Local Jianying MCP command entry point."""

__version__ = "3.7.0"


def main():
    from .server import main as run
    run()


if __name__ == "__main__":
    main()
