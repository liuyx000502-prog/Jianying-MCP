"""Local Jianying MCP command entry point."""

def main():
    from .server import main as run
    run()


if __name__ == "__main__":
    main()
