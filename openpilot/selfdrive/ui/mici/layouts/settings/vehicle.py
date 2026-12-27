from openpilot.system.ui.widgets.scroller import NavScroller
from openpilot.selfdrive.ui.mici.widgets.button import BigParamControl, BigMultiToggle
from openpilot.selfdrive.ui.ui_state import ui_state


class BigValueParamToggle(BigMultiToggle):
  """Cycles through labelled values of an int param (BigMultiParamToggle stores the option index)."""

  def __init__(self, text: str, param: str, options: list[tuple[str, int]], *, description: str = ""):
    super().__init__(text, [label for label, _ in options], select_callback=self._on_select, description=description)
    self._param = param
    self._values = [value for _, value in options]
    self.refresh()

  def _on_select(self, label: str):
    ui_state.params.put(self._param, self._values[self._options.index(label)])

  def refresh(self):
    value = ui_state.params.get(self._param, return_default=True)
    self.set_value(self._options[self._values.index(value)] if value in self._values else self._options[0])


def _is_fisker() -> bool:
  return ui_state.CP is not None and ui_state.CP.brand == "fisker"


class VehicleLayoutMici(NavScroller):
  """The comma 3X's Vehicle (Fisker) page and the steering / lane change settings the Fisker uses."""

  def __init__(self):
    super().__init__()

    # ---- Fisker (Settings > Vehicle > Fisker on the comma 3X) ----
    autospeed = BigParamControl("autospeed", "FiskerAutospeed",
                                description="With the car's ACC engaged, sunnypilot controls the speed: " +
                                            "following, curves, red lights, stop and go.\n" +
                                            "Off: the car's own ACC. Switches at once, even while driving.")
    acc_auto_speed = BigParamControl("acc auto-speed", "FiskerACCAutoSpeed",
                                     description="The car's ACC takes the speed limit it reads as its set speed.\n" +
                                                 "Applies at the next car start.")
    acc_terrain = BigParamControl("acc terrain mode", "FiskerACCTerrain",
                                  description="Tell the ADAS to run ACC in Terrain mode, for rough or loose roads.\n" +
                                              "Applies at the next car start.")
    basic_cruise = BigParamControl("engage from basic cruise", "FiskerBasicCruise", toggle_callback=self._on_basic_cruise,
                                   description="For Oceans without ACC coded: the car's basic hold-speed " +
                                               "cruise engages sunnypilot. Leave off if your car has ACC.\n" +
                                               "Applies at the next car start.")
    fisker = (autospeed, acc_auto_speed, acc_terrain, basic_cruise)
    for item in fisker:
      item.set_visible(_is_fisker)
    for item in (acc_auto_speed, acc_terrain, basic_cruise):
      item.set_enabled(ui_state.is_offroad)
    # without ACC coded (basic cruise) the car's ACC never comes on, so Autospeed can't do anything
    autospeed.set_enabled(lambda: not ui_state.params.get_bool("FiskerBasicCruise"))
    self._autospeed = autospeed

    # ---- steering (Settings > Steering > Customize MADS on the comma 3X) ----
    self._steering_on_brake = BigValueParamToggle("steering on brake", "MadsSteeringMode",
                                                  [("keep steering", 0), ("pause", 1), ("disengage", 2)],
                                                  description="What steering does when you press the brake.\n" +
                                                              "Pause: steering comes back when you let go of the brake.")
    self._steering_on_brake.set_enabled(ui_state.is_offroad)

    # ---- lane changes (Settings > Steering on the comma 3X) ----
    self._lane_change = BigValueParamToggle("auto lane change", "AutoLaneChangeTimer",
                                            [("off", -1), ("nudge", 0), ("nudgeless", 1), ("after 0.5 s", 2), ("after 1 s", 3),
                                             ("after 2 s", 4), ("after 3 s", 5)],
                                            description="With the indicator on: nudge = change lane once you nudge the wheel; " +
                                                        "nudgeless or a delay = change lane by itself.\n" +
                                                        "Only indicate when the lane is clear.")
    self._bsm_delay = BigParamControl("wait for blind spot", "AutoLaneChangeBsmDelay",
                                      description="A hands-free lane change waits while the blind spot " +
                                                  "monitor sees a car in the next lane.")
    self._bsm_delay.set_visible(lambda: (ui_state.params.get("AutoLaneChangeTimer", return_default=True) or 0) > 0)
    blinker_pause = BigParamControl("pause steering when indicating", "BlinkerPauseLateralControl",
                                    description="Pause steering while the indicator is on below the speed set below, " +
                                                "for turning at junctions.")
    self._blinker_speed = BigValueParamToggle("pause below", "BlinkerMinLateralControlSpeed",
                                              [("10", 10), ("15", 15), ("20", 20), ("25", 25), ("30", 30), ("40", 40)],
                                              description="Indicating below this speed (mph, or km/h with metric units) " +
                                                          "pauses steering.")
    self._blinker_speed.set_visible(lambda: ui_state.params.get_bool("BlinkerPauseLateralControl"))

    self._scroller.add_widgets([
      *fisker,
      self._steering_on_brake,
      self._lane_change,
      self._bsm_delay,
      blinker_pause,
      self._blinker_speed,
    ])

    self._param_toggles: tuple[BigParamControl, ...] = (*fisker, self._bsm_delay, blinker_pause)
    self._value_toggles: tuple[BigValueParamToggle, ...] = (self._steering_on_brake, self._lane_change, self._blinker_speed)

  def _on_basic_cruise(self, on: bool):
    self._autospeed.set_value("needs ACC coded" if on else "")

  def show_event(self):
    super().show_event()
    self._refresh()

  def _refresh(self):
    # mirror changes made elsewhere (OceanScape, sunnylink, the car start resetting a value)
    self._on_basic_cruise(ui_state.params.get_bool("FiskerBasicCruise"))
    for item in self._param_toggles:
      item.refresh()
    for value_item in self._value_toggles:
      value_item.refresh()


