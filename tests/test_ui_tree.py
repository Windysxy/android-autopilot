from android_autopilot.ui_tree import parse_bounds, parse_hierarchy_xml


SAMPLE_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.example.app" content-desc="" checkable="false" checked="false" clickable="false" enabled="true" focusable="false" focused="false" scrollable="false" long-clickable="false" bounds="[0,0][1080,2400]">
    <node index="0" text="" resource-id="com.example.app:id/btn_toggle" class="android.widget.LinearLayout" package="com.example.app" content-desc="" checkable="false" checked="false" clickable="true" enabled="true" focusable="true" focused="false" scrollable="false" long-clickable="false" bounds="[800,100][1020,180]">
      <node index="0" text="关闭" resource-id="com.example.app:id/btn_text" class="android.widget.TextView" package="com.example.app" content-desc="" checkable="false" checked="false" clickable="false" enabled="true" focusable="false" focused="false" scrollable="false" long-clickable="false" bounds="[840,120][980,160]" />
    </node>
    <node index="1" text="" resource-id="" class="android.view.View" package="com.example.app" content-desc="" checkable="false" checked="false" clickable="false" enabled="true" focusable="false" focused="false" scrollable="false" long-clickable="false" bounds="[0,0][0,0]" />
  </node>
</hierarchy>
"""


def test_parse_bounds():
    assert parse_bounds("[10,20][110,220]") == [10, 20, 110, 220]
    assert parse_bounds("[0,0][0,0]") is None
    assert parse_bounds("invalid") is None


def test_parse_hierarchy_rolls_up_clickable_label():
    elements = parse_hierarchy_xml(SAMPLE_XML, interactive_only=True)
    assert len(elements) == 1
    btn = elements[0]
    assert btn.index == 1
    assert btn.short_id() == "btn_toggle"
    assert btn.text == "关闭"
    assert btn.center == [910, 140]
    assert 'text="关闭"' in btn.format_line()
