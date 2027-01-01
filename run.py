#!/usr/bin/env python3
from app import create_app
from app.lib.logging_config import configure_logging
from app.sensors.light import routes as light_routes
from app.sensors.pump import routes as pump_routes

configure_logging(log_file="garden-api.log")

app = create_app("default")
if light_routes.controller:
    light_routes.controller.start()
if pump_routes.controller:
    pump_routes.controller.reset()

if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)
