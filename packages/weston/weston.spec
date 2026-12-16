# Utah: The pinned build root lacks libaml and neatvnc; leave this optional
# backend off until both libraries are available.
%bcond vnc 0

%global apiver 16

Name:           weston
Version:        16.0.93
Release:        %autorelease
Summary:        A lightweight and functional Wayland compositor

License:        MIT and CC-BY-SA-3.0
URL:            https://wayland.pages.freedesktop.org/weston/
Source0:        https://gitlab.freedesktop.org/wayland/%{name}/-/releases/%{version}/downloads/%{name}-%{version}.tar.xz

BuildRequires:  gcc
BuildRequires:  gcc-c++
BuildRequires:  glib2-devel
BuildRequires:  glslang
BuildRequires:  libjpeg-turbo-devel
BuildRequires:  lua-devel
%if %{with vnc}
BuildRequires:  pam-devel
%endif
# ninja-build is a dependency from meson
BuildRequires:  meson
%if %{with vnc}
BuildRequires:  (pkgconfig(aml1) >= 1.0.0 with pkgconfig(aml1) < 2.0.0)
%endif
BuildRequires:  pkgconfig(cairo) >= 1.10.0
BuildRequires:  pkgconfig(cairo-xcb)
BuildRequires:  pkgconfig(colord) >= 0.1.27
BuildRequires:  pkgconfig(dbus-1) >= 1.6
BuildRequires:  pkgconfig(egl)
BuildRequires:  pkgconfig(freerdp3)
BuildRequires:  pkgconfig(gbm) >= 21.3
BuildRequires:  pkgconfig(glesv2)
BuildRequires:  pkgconfig(lcms2)
BuildRequires:  (pkgconfig(libdisplay-info) >= 0.2.0 with pkgconfig(libdisplay-info) < 0.5.0)
BuildRequires:  pkgconfig(libdrm) >= 2.4.109
BuildRequires:  pkgconfig(libevdev)
BuildRequires:  pkgconfig(libinput) >= 0.8.0
BuildRequires:  pkgconfig(libpipewire-0.3)
BuildRequires:  pkgconfig(libpng)
BuildRequires:  pkgconfig(libseat) >= 0.6.1
BuildRequires:  pkgconfig(libsystemd) >= 209
BuildRequires:  pkgconfig(libudev) >= 136
# libunwind available only on selected arches
%ifarch %{arm} aarch64 hppa ia64 mips ppc %{power64} %{ix86} x86_64
BuildRequires:  libunwind-devel
%endif
BuildRequires:  pkgconfig(libva) >= 0.34.0
BuildRequires:  pkgconfig(libva-drm) >= 0.34.0
BuildRequires:  pkgconfig(libwebp)
BuildRequires:  pkgconfig(libxml-2.0) >= 2.6
BuildRequires:  pkgconfig(mtdev) >= 1.1.0
%if %{with vnc}
BuildRequires:  (pkgconfig(neatvnc) >= 1.0.0 with pkgconfig(neatvnc) < 2.0.0)
%endif
BuildRequires:  pkgconfig(pangocairo)
BuildRequires:  pkgconfig(pixman-1) >= 0.25.2
BuildRequires:  pkgconfig(vulkan)
BuildRequires:  pkgconfig(wayland-client) >= 1.22.0
BuildRequires:  pkgconfig(wayland-cursor)
BuildRequires:  pkgconfig(wayland-egl)
BuildRequires:  pkgconfig(wayland-protocols) >= 1.33
BuildRequires:  pkgconfig(wayland-scanner)
BuildRequires:  pkgconfig(wayland-server) >= 1.22
BuildRequires:  pkgconfig(x11)
BuildRequires:  pkgconfig(x11-xcb)
BuildRequires:  pkgconfig(xcb)
BuildRequires:  pkgconfig(xcb-cursor)
BuildRequires:  pkgconfig(xcb-composite)
BuildRequires:  pkgconfig(xcb-shm)
BuildRequires:  pkgconfig(xcb-xfixes)
BuildRequires:  pkgconfig(xcb-xkb)
BuildRequires:  pkgconfig(xcursor)
BuildRequires:  pkgconfig(xkbcommon)

Conflicts:      %{name} < 13.0.0-4
Obsoletes:      %{name} < 13.0.0-4
Requires:       %{name}-libs%{?_isa} = %{version}-%{release}
Requires:       mesa-dri-drivers

%description
Weston is a Wayland compositor designed for correctness, reliability,
predictability, and performance.
Out of the box, Weston provides a very basic desktop, or a full-featured
environment for non-desktop uses such as automotive, embedded, in-flight,
industrial, kiosks, set-top boxes and TVs.

%files
%if %{with vnc}
%config(noreplace) %{_sysconfdir}/pam.d/weston-remote-access
%endif
%license COPYING
%doc README.md
%{_bindir}/weston
%{_bindir}/weston-debug
%{_bindir}/weston-screenshooter
%{_bindir}/weston-tablet
%{_bindir}/weston-terminal
%dir %{_libdir}/weston
%{_libdir}/weston/desktop-shell.so
%{_libdir}/weston/hmi-controller.so
%{_libdir}/weston/ivi-shell.so
%{_libdir}/weston/lua-shell.so
%{_libdir}/weston/systemd-notify.so
%{_libdir}/weston/kiosk-shell.so
%{_libdir}/weston/libexec_weston.so*
%{_libexecdir}/weston-*
%{_libexecdir}/shell.lua
%{_mandir}/man1/*.1*
%{_mandir}/man5/*.5*
%{_mandir}/man7/*.7*
%dir %{_datadir}/weston
%{_datadir}/weston/*.png
%{_datadir}/weston/wayland.svg

%dnl --------------------------------------------------------------------

%package        session
Summary:        Weston desktop session
Conflicts:      %{name} < 13.0.0-4
Obsoletes:      %{name} < 13.0.0-4
Requires:       %{name} = %{version}-%{release}
BuildArch:      noarch

%description    session
Weston desktop session.

%files          session
%{_datadir}/wayland-sessions/weston.desktop

%dnl --------------------------------------------------------------------

%package        libs
Summary:        Weston compositor libraries
Conflicts:      %{name}-libs < 15.0.1-2
Obsoletes:      %{name}-libs < 15.0.1-2
Obsoletes:      %{name}-libs-plugin-pipewire < 16.0.0-1
Obsoletes:      %{name}-libs-plugin-remoting < 16.0.0-1
Recommends:     %{name}-libs-backend-rdp%{?_isa} = %{version}-%{release}
%if %{with vnc}
Recommends:     %{name}-libs-backend-vnc%{?_isa} = %{version}-%{release}
%endif

%description    libs
This package contains Weston compositor libraries.

%files          libs
%license COPYING
%dir %{_libdir}/libweston-%{apiver}
%{_libdir}/libweston-%{apiver}/color-lcms.so
%{_libdir}/libweston-%{apiver}/drm-backend.so
%{_libdir}/libweston-%{apiver}/gl-renderer.so
%{_libdir}/libweston-%{apiver}/headless-backend.so
%{_libdir}/libweston-%{apiver}/pipewire-backend.so
%{_libdir}/libweston-%{apiver}/vulkan-renderer.so
%{_libdir}/libweston-%{apiver}/wayland-backend.so
%{_libdir}/libweston-%{apiver}/x11-backend.so
%{_libdir}/libweston-%{apiver}/xwayland.so
%{_libdir}/libweston-%{apiver}.so.0*

%dnl --------------------------------------------------------------------

%package        libs-backend-rdp
Summary:        Weston RDP backend
Conflicts:      %{name}-libs < 15.0.1-2
Obsoletes:      %{name}-libs < 15.0.1-2
Requires:       %{name}-libs%{?_isa} = %{version}-%{release}

%description    libs-backend-rdp
This package contains the Weston RDP backend.

%files          libs-backend-rdp
%license COPYING
%{_libdir}/libweston-%{apiver}/rdp-backend.so

%dnl --------------------------------------------------------------------

%if %{with vnc}
%package        libs-backend-vnc
Summary:        Weston VNC backend
Conflicts:      %{name}-libs < 15.0.1-2
Obsoletes:      %{name}-libs < 15.0.1-2
Requires:       %{name}-libs%{?_isa} = %{version}-%{release}

%description    libs-backend-vnc
This package contains the Weston VNC backend.

%files          libs-backend-vnc
%license COPYING
%{_libdir}/libweston-%{apiver}/vnc-backend.so
%endif

%dnl --------------------------------------------------------------------

%package        demo
Summary:        Weston demo program files

%description    demo
This package contains Weston demo program files.

%files          demo
%license COPYING
%{_bindir}/weston-calibrator
%{_bindir}/weston-clickdot
%{_bindir}/weston-cliptest
%{_bindir}/weston-color
%{_bindir}/weston-constraints
%{_bindir}/weston-dnd
%{_bindir}/weston-editor
%{_bindir}/weston-eventdemo
%{_bindir}/weston-flower
%{_bindir}/weston-fullscreen
%{_bindir}/weston-image
%{_bindir}/weston-multi-resource
%{_bindir}/weston-presentation-shm
%{_bindir}/weston-resizor
%{_bindir}/weston-scaler
%{_bindir}/weston-simple-damage
%{_bindir}/weston-content_protection
%{_bindir}/weston-simple-dmabuf-egl
%{_bindir}/weston-simple-dmabuf-feedback
%{_bindir}/weston-simple-dmabuf-v4l
%{_bindir}/weston-simple-dmabuf-vulkan
%{_bindir}/weston-simple-egl
%{_bindir}/weston-simple-shm
%{_bindir}/weston-simple-timing
%{_bindir}/weston-simple-touch
%{_bindir}/weston-simple-vulkan
%{_bindir}/weston-smoke
%{_bindir}/weston-stacking
%{_bindir}/weston-subsurfaces
%{_bindir}/weston-touch-calibrator
%{_bindir}/weston-transformed

%dnl --------------------------------------------------------------------

%package        devel
Summary:        Common headers for weston
# Automatically converted from old format: MIT - review is highly recommended.
License:        MIT
Requires:       %{name}%{?_isa} = %{version}-%{release}
Requires:       %{name}-libs%{?_isa} = %{version}-%{release}

%description    devel
Common headers for weston

%files          devel
%{_includedir}/libweston-%{apiver}/
%{_includedir}/weston/
%{_libdir}/pkgconfig/libweston-%{apiver}.pc
%{_libdir}/pkgconfig/weston.pc
%{_libdir}/libweston-%{apiver}.so
%{_datadir}/pkgconfig/libweston-%{apiver}-protocols.pc
%{_datadir}/libweston-%{apiver}/protocols/

%dnl --------------------------------------------------------------------

%prep
%autosetup -p1

%build
%if %{with vnc}
%meson -Dbackend-vnc=true
%else
%meson -Dbackend-vnc=false
%endif
%meson_build

%install
%meson_install

%check
# may be standalone tests can be done
#%%meson_test

%changelog
%autochangelog
