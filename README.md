# Intellect Dashboard

## Install on Home Assistant

You need Home Assistant 2025.1.0 or newer and [HACS](https://hacs.xyz) (the Home Assistant Community Store).

**With HACS (recommended)**

1. In Home Assistant open **HACS**.
2. Click the three dots at the top right and choose **Custom repositories**.
3. Paste `https://github.com/marlonpdavids-stack/quinteca-intellect-panel`, choose the type **Integration** and click **Add**.
4. Search for **Intellect Dashboard** in HACS and click **Download** (choose the newest version).
5. **Restart Home Assistant** (Settings, System, the power button at the top right, Restart).
6. Go to **Settings, Devices & services, Add integration**, search for **Intellect** and add it. Type the title you want in the sidebar (the default is "Intellect") and click **Submit**.
7. **Intellect** now appears in the sidebar and opens at `https://<your-home-assistant>/intellect`. Press Ctrl+F5 (or clear the browser cache) if the page looks old.

If you also want KNX thermostats and KNX devices, the Home Assistant **KNX** integration must already be set up.

**Without HACS (manual)**

1. Download the newest zip from the [Releases page](https://github.com/marlonpdavids-stack/quinteca-intellect-panel/releases) and unpack it.
2. Copy the folder inside `custom_components` (`quint` or `intellect`) into the `custom_components` folder of your Home Assistant configuration, next to `configuration.yaml`. Create `custom_components` if it does not exist.
3. Restart Home Assistant and do step 6 above.

**Update:** HACS shows an update when a new version is published. Click **Update**, restart Home Assistant and reload the page in your browser.

**Only one of the two packages:** Quint (`quint`) and Intellect (`intellect`) cannot run together. Install one of them.

## Set up a wall panel

1. On the tablet, install the Home Assistant app or the Quinteca app and sign in with the home's normal (non-admin) panel user. Open Intellect.
2. On your own phone or computer, signed in as an admin, open Intellect, **Settings, Wall panels**. The tablet is under **New screens** within a few seconds.
3. Press **Add**. The tablet shows a large number, so you know it is the right one. Choose a name and press **Save**.

Nothing is typed on the tablet. Phones and computers are listed apart under **Other devices**; they never alert and are never sent to the portal.

- **Show number** tells you which panel is which. **Replace tablet** gives a new tablet the name and history of the old one. **Remove** is final: a removed tablet goes back to New screens if Intellect is still open on it.
- **Companion app:** Intellect links it by itself when exactly one app of the same user and model is registered. Otherwise it asks you to choose. For waking to work, set on the tablet: Settings, Companion app, Servers, **Persistent connection: Always**; Android Settings, Apps, Home Assistant: battery **Unrestricted** and **Display over other apps** allowed.
- **Controls**, per panel: hide the Home Assistant menu (sidebar), and brightness by time of day. They are kept in Home Assistant and sent again when the tablet comes back, so a restart never loses them. Brightness needs the Companion app and its Android permission **Modify system settings**; the tablet asks for it the first time. **Use these settings on every panel** copies them.
- A newly linked tablet gets the wall settings by itself: screen stays on, connection always open.
- **Quinteca alerts:** fill in the **Site code** and **Portal key** once per home.
