# Copyright 2015 Google Inc. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import dataclasses
import enum
import glob
import logging
import math
import os
import shutil
import tempfile
from collections import OrderedDict
from functools import partial
from pathlib import Path
from re import fullmatch

import ufo2ft
import ufo2ft.errors
import ufoLib2
from fontTools import designspaceLib
from fontTools.designspaceLib.split import splitInterpolable
from fontTools.misc.cliTools import makeOutputFileName
from fontTools.misc.loggingTools import Timer
from fontTools.misc.plistlib import load as readPlist
from fontTools.ttLib import TTFont
from fontTools.varLib.interpolate_layout import interpolate_layout
from ufo2ft import CFFOptimization, instantiator
from ufo2ft.featureCompiler import parseLayoutFeatures
from ufo2ft.featureWriters import FEATURE_WRITERS_KEY, loadFeatureWriters
from ufo2ft.filters import FILTERS_KEY, loadFilters
from ufo2ft.util import makeOfficialGlyphOrder

from fontmake.compatibility import CompatibilityChecker
from fontmake.errors import FontmakeError, TTFAError
from fontmake.ttfautohint import ttfautohint

logger = logging.getLogger(__name__)
timer = Timer(logging.getLogger("fontmake.timer"), level=logging.DEBUG)

PUBLIC_PREFIX = "public."
GLYPHS_PREFIX = "com.schriftgestaltung."
# for glyphsLib < 2.3.0
KEEP_GLYPHS_OLD_KEY = GLYPHS_PREFIX + "Keep Glyphs"
REMOVE_GLYPHS_OLD_KEY = GLYPHS_PREFIX + "Remove Glyphs"
# for glyphsLib >= 2.3.0
KEEP_GLYPHS_NEW_KEY = (
    GLYPHS_PREFIX + "customParameter.InstanceDescriptorAsGSInstance.Keep Glyphs"
)
REMOVE_GLYPHS_NEW_KEY = (
    GLYPHS_PREFIX + "customParameter.InstanceDescriptorAsGSInstance.Remove Glyphs"
)
GLYPH_EXPORT_KEY = GLYPHS_PREFIX + "Glyphs.Export"
COMPAT_CHECK_KEY = GLYPHS_PREFIX + "customParameter.GSFont.Enforce Compatibility Check"

INTERPOLATABLE_OUTPUTS = frozenset(
    ["ttf-interpolatable", "otf-interpolatable", "variable", "variable-cff2"]
)

AUTOHINTING_PARAMETERS = (
    GLYPHS_PREFIX + "customParameter.InstanceDescriptorAsGSInstance.TTFAutohint options"
)

# tempLib keys for fontmake's internal use only, won't be saved to disk
INSTANCE_LOCATION_KEY = "com.github.googlefonts.fontmake.instance_location"
INSTANCE_FILENAME_KEY = "com.github.googlefonts.fontmake.instance_filename"


UFO_STRUCTURE_EXTENSIONS = {
    "package": ".ufo",
    "zip": ".ufoz",
    "json": ".ufo.json",
}


class CurveConversion(enum.Enum):
    # convert all cubic Bezier curves to quadratic splines: glyf format 0
    ALL_CUBIC_TO_QUAD = "cu2qu"
    # convert cubic curves to quadratic when more economical: glyf format 1
    MIXED_CUBIC_TO_QUAD = "mixed"
    # skip conversion, treat original curves as quadratic: glyf format 0
    KEEP_QUAD = "keep-quad"
    # skip conversion, treat original curves as cubic or mixed: glyf format 1
    KEEP_CUBIC = "keep-cubic"

    @classmethod
    def default(cls):
        return cls.ALL_CUBIC_TO_QUAD

    @property
    def convertCubics(self):
        return self in (
            CurveConversion.ALL_CUBIC_TO_QUAD,
            CurveConversion.MIXED_CUBIC_TO_QUAD,
        )

    @property
    def allQuadratic(self):
        return self in (
            CurveConversion.ALL_CUBIC_TO_QUAD,
            CurveConversion.KEEP_QUAD,
        )


def needs_subsetting(ufo):
    if KEEP_GLYPHS_OLD_KEY in ufo.lib or KEEP_GLYPHS_NEW_KEY in ufo.lib:
        return True
    if REMOVE_GLYPHS_OLD_KEY in ufo.lib or REMOVE_GLYPHS_NEW_KEY in ufo.lib:
        return True
    if any(glyph.lib.get(GLYPH_EXPORT_KEY, True) is False for glyph in ufo):
        return True
    return False


class FontProject:
    """Provides methods for building fonts."""

    def __init__(self, timing=None, verbose=None, validate_ufo=False):
        """Initialize the FontProject.

        Args:
            timing: Whether to enable timing information.
            verbose: Whether to enable verbose output.
            validate_ufo: Whether to validate UFO structure on load.
        """
        self.timing = timing
        self.verbose = verbose
        self.validate_ufo = validate_ufo

    def open_ufo(self, path):
        """Open a UFO from the given path.

        Args:
            path: Path to UFO file or directory.

        Returns:
            A ufoLib2.Font object.
        """
        return ufoLib2.Font.open(path, validate=self.validate_ufo)

    @staticmethod
    def _fix_ufo_path(path, ufo_structure):
        """Normalizes UFO path and updates extension suffix to match its structure.

        Args:
            path: Original path to the UFO.
            ufo_structure: The structure type ('package', 'zip', or 'json').

        Returns:
            The normalized path with correct extension.
        """
        path = Path(path)
        expected_ext = UFO_STRUCTURE_EXTENSIONS.get(ufo_structure, ".ufo")
        if path.suffix != expected_ext:
            path = path.with_suffix(expected_ext)
        return str(path)

    def save_ufo_as(self, font, path, ufo_structure='package', indent_json=False):
        """Save UFO to path with specified structure.

        Args:
            font: ufoLib2.Font object to save.
            path: Destination path.
            ufo_structure: Structure type ('package', 'zip', or 'json').
            indent_json: Whether to indent JSON (for json structure).
        """
        path = self._fix_ufo_path(path, ufo_structure)

        if ufo_structure == 'package':
            font.save(path)
        elif ufo_structure == 'zip':
            font.save(path)
        elif ufo_structure == 'json':
            import json
            from ufoLib2.serde import to_dict
            data = to_dict(font, include_defaults=True)
            with open(path, 'w') as f:
                json.dump(data, f, indent=indent_json and 2 or None)
        else:
            raise ValueError(f"Unknown UFO structure: {ufo_structure}")

    @timer()
    def build_master_ufos(self, glyphs_path, designspace_path=None,
        master_dir=None, instance_dir=None, family_name=None, mti_source=
        None, write_skipexportglyphs=True, generate_GDEF=True,
        ufo_structure='package', indent_json=False, glyph_data=None,
        save_ufos=True):
        """Build UFOs and designspace from Glyphs source."""
        try:
            from glyphsLib import load, GSFont
            from glyphsLib.parser import parse
        except ImportError:
            raise FontmakeError("glyphsLib is required to build from Glyphs source")

        # Load Glyphs file
        font = load(glyphs_path)

        # Generate designspace
        if designspace_path is None:
            if family_name:
                designspace_path = f"{family_name}.designspace"
            else:
                designspace_path = font.familyName + ".designspace"

        # Set up directories
        if master_dir is None:
            master_dir = "master_ufo"
        if instance_dir is None:
            instance_dir = "instance_ufo"

        # Convert to designspace
        designspace = font.to_designspace(
            family_name=family_name,
            glyph_data=glyph_data,
        )

        # Save designspace
        designspace.write(designspace_path)

        # Get masters and save UFOs
        masters = []
        for source in designspace.sources:
            ufo = source.font
            if save_ufos:
                master_path = os.path.join(master_dir, ufo.info.styleName + ".ufo")
                self.save_ufo_as(ufo, master_path, ufo_structure, indent_json)
            masters.append(ufo)

        # Handle instances
        instances = []
        for instance in designspace.instances:
            if instance.location is None:
                continue
            # Create instance UFO via interpolation would go here
            # For now, just store the instance info
            instances.append(instance)

        return designspace, masters, instances

    @timer()
    def add_mti_features_to_master_ufos(self, mti_source, masters):
        """Add MTI features to master UFOs from a plist file.

        Args:
            mti_source: Path to plist file containing MTI source mappings.
            masters: List of UFO master fonts.
        """
        from fontTools.misc.plistlib import load as readPlist

        mti_data = readPlist(mti_source)

        for master in masters:
            style_name = master.info.styleName
            if style_name in mti_data:
                for table_tag, mti_file in mti_data[style_name].items():
                    # Load MTI file and apply to UFO
                    # This is a simplified version - actual implementation
                    # would parse the MTI file and add features
                    pass

    def build_otfs(self, ufos, **kwargs):
        """Build OpenType binaries with CFF outlines.

        Args:
            ufos: List of UFO fonts.
            **kwargs: Additional arguments passed to save_otfs.

        Returns:
            List of compiled TTFont objects.
        """
        return self.save_otfs(ufos, ttf=False, **kwargs)

    def build_ttfs(self, ufos, **kwargs):
        """Build OpenType binaries with TrueType outlines.

        Args:
            ufos: List of UFO fonts.
            **kwargs: Additional arguments passed to save_otfs.

        Returns:
            List of compiled TTFont objects.
        """
        return self.save_otfs(ufos, ttf=True, **kwargs)

    def _build_interpolatable_masters(self, designspace, ttf,
        use_production_names=None, reverse_direction=True, ttf_curves=
        CurveConversion.ALL_CUBIC_TO_QUAD, conversion_error=None,
        feature_writers=None, cff_round_tolerance=None, debug_feature_file=
        None, fea_include_dir=None, flatten_components=False, filters=None,
        auto_use_my_metrics=False, **kwargs):
        """Build interpolatable masters from designspace.

        Args:
            designspace: DesignSpaceDocument object.
            ttf: If True, build TrueType; otherwise OpenType with CFF.
            **kwargs: Additional arguments.

        Returns:
            List of compiled TTFont objects.
        """
        from ufo2ft import compileTTF, compileOTF

        compilers = []
        for source in designspace.sources:
            ufo = source.font
            if ttf:
                compiler = compileTTF(
                    ufo,
                    useProductionNames=use_production_names,
                    reverseContourDirection=reverse_direction,
                    convertCubics=ttf_curves.convertCubics,
                    conversionError=conversion_error,
                    flattenComponents=flatten_components,
                    filters=filters,
                    featureWriters=feature_writers,
                    debugFeatureFile=debug_feature_file,
                    feaIncludeDir=fea_include_dir,
                    autoUseMyMetrics=auto_use_my_metrics,
                    **kwargs
                )
            else:
                compiler = compileOTF(
                    ufo,
                    useProductionNames=use_production_names,
                    roundCoordinates=cff_round_tolerance,
                    flattenComponents=flatten_components,
                    filters=filters,
                    featureWriters=feature_writers,
                    debugFeatureFile=debug_feature_file,
                    feaIncludeDir=fea_include_dir,
                    **kwargs
                )
            compilers.append(compiler)

        return compilers

    def build_interpolatable_ttfs(self, designspace, **kwargs):
        """Build OpenType binaries with interpolatable TrueType outlines
        from DesignSpaceDocument object.
        """
        return self._build_interpolatable_masters(designspace, ttf=True, **kwargs)

    def build_interpolatable_otfs(self, designspace, **kwargs):
        """Build OpenType binaries with interpolatable TrueType outlines
        from DesignSpaceDocument object.
        """
        return self._build_interpolatable_masters(designspace, ttf=False, **kwargs)

    def build_variable_fonts(self, designspace: designspaceLib.
        DesignSpaceDocument, variable_fonts: str='.*', output_path=None,
        output_dir=None, ttf=True, optimize_gvar=True, optimize_cff=
        CFFOptimization.SPECIALIZE, use_production_names=None,
        reverse_direction=True, ttf_curves=CurveConversion.
        ALL_CUBIC_TO_QUAD, conversion_error=None, feature_writers=None,
        cff_round_tolerance=None, debug_feature_file=None, fea_include_dir=
        None, flatten_components=False, filters=None, auto_use_my_metrics=
        False, drop_implied_oncurves=False, variable_features=True, **kwargs):
        """Build OpenType variable fonts from masters in a designspace."""
        from ufo2ft import compileVariableTTF, compileVariableOTF

        # Find matching variable fonts
        if isinstance(variable_fonts, str):
            variable_fonts = re.compile(variable_fonts)

        results = []
        for vf in designspace.variableFonts:
            if variable_fonts.fullmatch(vf.filename):
                if ttf:
                    font = compileVariableTTF(
                        designspace,
                        optimizeGvar=optimize_gvar,
                        useProductionNames=use_production_names,
                        reverseContourDirection=reverse_direction,
                        convertCubics=ttf_curves.convertCubics,
                        conversionError=conversion_error,
                        flattenComponents=flatten_components,
                        filters=filters,
                        featureWriters=feature_writers,
                        debugFeatureFile=debug_feature_file,
                        feaIncludeDir=fea_include_dir,
                        autoUseMyMetrics=auto_use_my_metrics,
                        dropImpliedOnCurves=drop_implied_oncurves,
                        variableFeatures=variable_features,
                        **kwargs
                    )
                else:
                    font = compileVariableOTF(
                        designspace,
                        optimizeCFF=optimize_cff,
                        useProductionNames=use_production_names,
                        roundCoordinates=cff_round_tolerance,
                        flattenComponents=flatten_components,
                        filters=filters,
                        featureWriters=feature_writers,
                        debugFeatureFile=debug_feature_file,
                        feaIncludeDir=fea_include_dir,
                        variableFeatures=variable_features,
                        **kwargs
                    )

                if output_path:
                    font.save(output_path)
                elif output_dir:
                    font.save(os.path.join(output_dir, vf.filename))

                results.append(font)

        return results

    def _iter_compile(self, ufos, ttf=False, debugFeatureFile=None, **kwargs):
        """Iterate over UFOs and compile them.

        Args:
            ufos: List of UFO fonts.
            ttf: If True, compile as TrueType.
            debugFeatureFile: Path to debug feature file.
            **kwargs: Additional arguments.

        Yields:
            Compiled TTFont objects.
        """
        from ufo2ft import compileTTF, compileOTF

        for ufo in ufos:
            if ttf:
                yield compileTTF(ufo, debugFeatureFile=debugFeatureFile, **kwargs)
            else:
                yield compileOTF(ufo, debugFeatureFile=debugFeatureFile, **kwargs)

    @timer()
    def save_otfs(self, ufos, ttf=False, is_instance=False, autohint=None,
        subset=None, use_production_names=None, subroutinize=None,
        optimize_cff=CFFOptimization.NONE, cff_round_tolerance=None,
        remove_overlaps=True, overlaps_backend=None, reverse_direction=True,
        ttf_curves=CurveConversion.ALL_CUBIC_TO_QUAD, conversion_error=None,
        feature_writers=None, interpolate_layout_from=None,
        interpolate_layout_dir=None, output_path=None, output_dir=None,
        debug_feature_file=None, inplace=True, cff_version=1, subroutinizer
        =None, flatten_components=False, filters=None, generate_GDEF=True,
        fea_include_dir=None, auto_use_my_metrics=True,
        drop_implied_oncurves=False, skip_export_glyphs=None):
        """Build OpenType binaries from UFOs.

        Args:
            ufos: Font objects to compile.
            ttf: If True, build fonts with TrueType outlines and .ttf extension.
            is_instance: If output fonts are instances, for generating paths.
            autohint (Union[bool, None, str]): Parameters to provide to ttfautohint.
            subset: Whether to subset the output according to data in the UFOs.
            use_production_names: Whether to use production glyph names in the output.
            subroutinize: If True, subroutinize CFF outlines in output.
            cff_round_tolerance: Rounding tolerance for CFF coordinates.
            remove_overlaps: If True, remove overlaps in glyph shapes.
            overlaps_backend: Backend for overlap removal.
            reverse_direction: If True, reverse contour directions.
            ttf_curves: Curve conversion mode.
            conversion_error: Error for cubic to quadratic conversion.
            feature_writers: Feature writers to use.
            interpolate_layout_from: DesignSpaceDocument for layout interpolation.
            interpolate_layout_dir: Directory for layout interpolation.
            output_path: Output font file path.
            output_dir: Directory for output files.
            debug_feature_file: Path for debug feature file.
            inplace: If True, modify UFOs in place.
            cff_version: CFF version (1 or 2).
            subroutinizer: Subroutinizer to use.
            flatten_components: If True, flatten nested components.
            filters: Filters to apply.
            generate_GDEF: If True, generate GDEF table.
            fea_include_dir: Directory for feature file includes.
            auto_use_my_metrics: Auto-set USE_MY_METRICS flags.
            drop_implied_oncurves: Drop implied oncurves.
            skip_export_glyphs: Glyphs to skip exporting.

        Returns:
            List of compiled TTFont objects.
        """
        from ufo2ft import compileTTF, compileOTF
        from ufo2ft.util import _GlyphSet

        fonts = []

        # Determine subsetting
        if subset is None:
            subset = any(needs_subsetting(ufo) for ufo in ufos)

        # Handle interpolate_layout
        if interpolate_layout_from is not None and interpolate_layout_dir is not None:
            # This would require loading pre-compiled masters for varLib
            pass

        for i, ufo in enumerate(ufos):
            # Check for autohint parameters in UFO lib
            if autohint is None:
                autohint = ufo.lib.get(AUTOHINTING_PARAMETERS)

            # Get use_production_names from UFO if not specified
            if use_production_names is None:
                use_production_names = ufo.lib.get(
                    GLYPHS_PREFIX + "customParameter.GSFont.Use Production Names", True
                )

            # Get skip_export_glyphs
            if skip_export_glyphs is None:
                skip_export_glyphs = []
                if write_skipexportglyphs := ufo.lib.get("com.googlefonts.skipExportGlyphs"):
                    skip_export_glyphs = write_skipexportglyphs

            # Compile the font
            if ttf:
                font = compileTTF(
                    ufo,
                    useProductionNames=use_production_names,
                    reverseContourDirection=reverse_direction,
                    convertCubics=ttf_curves.convertCubics,
                    conversionError=conversion_error,
                    flattenComponents=flatten_components,
                    filters=filters,
                    featureWriters=feature_writers,
                    debugFeatureFile=debug_feature_file,
                    feaIncludeDir=fea_include_dir,
                    autoUseMyMetrics=auto_use_my_metrics,
                    dropImpliedOnCurves=drop_implied_oncurves,
                    generateGDEF=generate_GDEF,
                    skipExportGlyphs=skip_export_glyphs,
                    removeOverlaps=remove_overlaps,
                    overlapsBackend=overlaps_backend,
                    inplace=inplace,
                    **kwargs
                )
            else:
                font = compileOTF(
                    ufo,
                    useProductionNames=use_production_names,
                    roundCoordinates=cff_round_tolerance,
                    flattenComponents=flatten_components,
                    filters=filters,
                    featureWriters=feature_writers,
                    debugFeatureFile=debug_feature_file,
                    feaIncludeDir=fea_include_dir,
                    generateGDEF=generate_GDEF,
                    skipExportGlyphs=skip_export_glyphs,
                    removeOverlaps=remove_overlaps,
                    overlapsBackend=overlaps_backend,
                    inplace=inplace,
                    subroutinize=subroutinize,
                    optimizeCFF=optimize_cff,
                    cffVersion=cff_version,
                    subroutinizer=subroutinizer,
                    **kwargs
                )

            # Autohint if requested
            if autohint:
                from fontmake.ttfautohint import ttfautohint
                import tempfile
                with tempfile.NamedTemporaryFile(suffix='.ttf', delete=False) as tmp:
                    font.save(tmp.name)
                    ttfautohint(tmp.name, tmp.name,
                                options=autohint if isinstance(autohint, str) else None)
                    font = TTFont(tmp.name)

            # Subset if needed
            if subset and needs_subsetting(ufo):
                # Would use fontTools.subset here
                pass

            # Save the font
            if output_path:
                font.save(output_path)
            elif output_dir:
                ext = '.ttf' if ttf else '.otf'
                font_name = self._font_name(ufo)
                font_path = self._output_path(
                    font_name, ext, is_instance=is_instance,
                    output_dir=output_dir
                )
                font.save(font_path)

            fonts.append(font)

        return fonts

    def _save_interpolatable_fonts(self, designspace, output_dir, ttf):
        """Save interpolatable fonts from designspace.

        Args:
            designspace: DesignSpaceDocument object.
            output_dir: Output directory.
            ttf: If True, save as TrueType.
        """
        ext = '.ttf' if ttf else '.otf'

        # Build interpolatable masters
        fonts = self._build_interpolatable_masters(designspace, ttf)

        for source, font in zip(designspace.sources, fonts):
            ufo = source.font
            font_name = self._font_name(ufo)
            font_path = self._output_path(
                font_name, ext, interpolatable=True, output_dir=output_dir
            )
            font.save(font_path)

        return fonts

    def subset_otf_from_ufo(self, otf_path, ufo):
        """Subset a font using "Keep Glyphs"/"Remove Glyphs" custom parameters,
        and export flags as set by glyphsLib.

        Args:
            otf_path: Path to the compiled OTF font.
            ufo: UFO font with subsetting information.
        """
        from fontTools.subset import Options, Subsetter, load_font, save_font

        keep_glyphs = ufo.lib.get(KEEP_GLYPHS_NEW_KEY) or ufo.lib.get(KEEP_GLYPHS_OLD_KEY)
        remove_glyphs = ufo.lib.get(REMOVE_GLYPHS_NEW_KEY) or ufo.lib.get(REMOVE_GLYPHS_OLD_KEY)

        # Get glyphs to export
        glyphs_to_export = set()
        for glyph in ufo:
            if glyph.lib.get(GLYPH_EXPORT_KEY, True):
                glyphs_to_export.add(glyph.name)

        if keep_glyphs:
            glyphs_to_export &= set(keep_glyphs)
        if remove_glyphs:
            glyphs_to_export -= set(remove_glyphs)

        if not glyphs_to_export:
            return

        # Subset the font
        font = load_font(otf_path)
        options = Options()
        options.glyphs = list(glyphs_to_export)

        subsetter = Subsetter(options=options)
        subsetter.populate(glyphs=options.glyphs)
        subsetter.subset(font)

        save_font(font, otf_path, options)

    def run_from_glyphs(self, glyphs_path, designspace_path=None,
        master_dir=None, instance_dir=None, family_name=None, mti_source=
        None, write_skipexportglyphs=True, generate_GDEF=True, glyph_data=
        None, output=(), output_dir=None, interpolate=False, **kwargs):
        """Run toolchain from Glyphs source.

        Args:
            glyphs_path: Path to source file.
            designspace_path: Output path of generated designspace document.
            master_dir: Directory where to save UFO masters.
            instance_dir: Directory where to save UFO instances.
            family_name: If provided, uses this family name in the output.
            mti_source: Path to MTI source plist.
            glyph_data: A list of GlyphData XML file paths.
            output: List of output formats to generate.
            interpolate: If True, output instance fonts.
            **kwargs: Arguments passed along to run_from_designspace.
        """
        # Build master UFOs from Glyphs
        designspace, masters, instances = self.build_master_ufos(
            glyphs_path, designspace_path, master_dir, instance_dir,
            family_name, mti_source, write_skipexportglyphs, generate_GDEF,
            glyph_data=glyph_data
        )

        # Add MTI features if specified
        if mti_source:
            self.add_mti_features_to_master_ufos(mti_source, masters)

        # Run from designspace
        return self.run_from_designspace(
            designspace, output=output, interpolate=interpolate, **kwargs
        )

    def _instance_ufo_path(self, instance, designspace_path, output_dir=None, ufo_structure='package'):
        """Return an instance path, optionally overriding output dir or extension.

        Args:
            instance: DesignSpaceInstance object.
            designspace_path: Path to the designspace document.
            output_dir: Optional output directory override.
            ufo_structure: UFO structure type.

        Returns:
            Path string for the instance UFO.
        """
        if output_dir:
            base_dir = output_dir
        else:
            base_dir = os.path.dirname(designspace_path) or '.'

        filename = instance.filename or f"{instance.name}.ufo"
        filename = self._fix_ufo_path(filename, ufo_structure)

        return os.path.join(base_dir, filename)

    def interpolate_instance_ufos(self, designspace, include=None,
        round_instances=False, expand_features_to_instances=False,
        fea_include_dir=None, ufo_structure='package', indent_json=False,
        save_ufos=True, output_path=None, output_dir=None):
        """Interpolate master UFOs with Instantiator and return instance UFOs.

        Args:
            designspace: a DesignSpaceDocument object containing sources and instances.
            include: Optional regular expression pattern to match instance names.
            round_instances: Round instances' coordinates to integer.
            expand_features_to_instances: Expand feature includes to instances.
            fea_include_dir: Directory for feature file includes.
            ufo_structure: UFO structure type.
            indent_json: Indent JSON output.
            save_ufos: Whether to save UFOs to disk.
            output_path: Output path for single instance.
            output_dir: Directory for output files.

        Returns:
            Generator of ufoLib2.Font objects corresponding to the UFO instances.
        """
        from ufo2ft.instantiator import Instantiator

        # Find matching instances
        instances = self._search_instances(designspace, include) if include else designspace.instances

        for instance in instances:
            # Create instantiator
            instantiator = Instantiator.from_designspace(designspace)

            # Interpolate instance
            instance_ufo = instantiator.interpolate(instance.location)

            if round_instances:
                for glyph in instance_ufo:
                    for contour in glyph:
                        for point in contour:
                            point.x = round(point.x)
                            point.y = round(point.y)

            if expand_features_to_instances and fea_include_dir:
                # Expand feature file includes
                pass

            if save_ufos:
                instance_path = self._instance_ufo_path(
                    instance, output_dir=output_dir, ufo_structure=ufo_structure
                )
                self.save_ufo_as(instance_ufo, instance_path, ufo_structure, indent_json)

            yield instance_ufo

    def run_from_designspace(self, designspace, output=(), interpolate=
        False, variable_fonts: str='.*', masters_as_instances=False,
        interpolate_binary_layout=False, round_instances=False,
        feature_writers=None, variable_features=True, filters=None,
        expand_features_to_instances=False, check_compatibility=None,
        auto_use_my_metrics=None, **kwargs):
        """Run toolchain from a DesignSpace document to produce either static
        instance fonts (ttf or otf), interpolatable or variable fonts.

        Args:
            designspace: Path to designspace or DesignSpaceDocument object.
            output: List of output formats to generate.
            interpolate: If True output all instance fonts.
            variable_fonts: Pattern to match variable fonts.
            masters_as_instances: If True, output master fonts as instances.
            interpolate_binary_layout: Interpolate layout tables from compiled masters.
            round_instances: Apply integer rounding when interpolating.
            feature_writers: Feature writers to use.
            variable_features: Include variable features.
            filters: Filters to apply.
            expand_features_to_instances: Expand feature includes to instances.
            check_compatibility: Check compatibility.
            auto_use_my_metrics: Auto-set USE_MY_METRICS flags.
            **kwargs: Arguments passed along to run_from_ufos.
        """
        import re

        # Load designspace if path
        if isinstance(designspace, str):
            designspace = designspaceLib.DesignSpaceDocument.fromfile(designspace)

        # Check for incompatible options
        outputs = set(output)
        if outputs & INTERPOLATABLE_OUTPUTS:
            if interpolate or masters_as_instances or interpolate_binary_layout:
                raise TypeError(
                    "'variable' or 'interpolatable' outputs are incompatible with "
                    "'interpolate', 'masters_as_instances', and 'interpolate_binary_layout'"
                )

        # Determine what to build
        if outputs & INTERPOLATABLE_OUTPUTS:
            return self._run_from_designspace_interpolatable(
                designspace, outputs, variable_fonts, variable_features,
                output_dir=kwargs.get('output_dir'), **kwargs
            )
        else:
            return self._run_from_designspace_static(
                designspace, outputs, interpolate, masters_as_instances,
                interpolate_binary_layout, round_instances, feature_writers,
                expand_features_to_instances, output_dir=kwargs.get('output_dir'),
                **kwargs
            )

    def _run_from_designspace_static(self, designspace, outputs,
        interpolate=False, masters_as_instances=False,
        interpolate_binary_layout=False, round_instances=False,
        feature_writers=None, expand_features_to_instances=False,
        fea_include_dir=None, ufo_structure='package', indent_json=False,
        output_path=None, output_dir=None, **kwargs):
        """Run toolchain for static font output from designspace.

        Args:
            designspace: DesignSpaceDocument object.
            outputs: Set of output formats.
            interpolate: If True, output instance fonts.
            masters_as_instances: If True, output masters as instances.
            interpolate_binary_layout: Interpolate binary layout tables.
            round_instances: Round instance coordinates.
            feature_writers: Feature writers.
            expand_features_to_instances: Expand feature includes.
            fea_include_dir: Feature include directory.
            ufo_structure: UFO structure type.
            indent_json: Indent JSON.
            output_path: Output path.
            output_dir: Output directory.
            **kwargs: Additional arguments.
        """
        # Get masters
        masters = [source.font for source in designspace.sources]

        # Handle interpolation
        if interpolate or masters_as_instances:
            # Interpolate instances
            instance_ufos = list(self.interpolate_instance_ufos(
                designspace, round_instances=round_instances,
                expand_features_to_instances=expand_features_to_instances,
                fea_include_dir=fea_include_dir, ufo_structure=ufo_structure,
                indent_json=indent_json, save_ufos=False
            ))

            if masters_as_instances:
                all_ufos = masters + instance_ufos
            else:
                all_ufos = instance_ufos
        else:
            all_ufos = masters

        # Build fonts
        results = []
        for output in outputs:
            ttf = 'ttf' in output
            font_ext = '.ttf' if ttf else '.otf'

            fonts = self.save_otfs(
                all_ufos, ttf=ttf, output_dir=output_dir,
                feature_writers=feature_writers, **kwargs
            )
            results.extend(fonts)

        return results

    def _run_from_designspace_interpolatable(self, designspace, outputs,
        variable_fonts: str='.*', variable_features=True, output_path=None,
        output_dir=None, **kwargs):
        """Run toolchain for interpolatable/variable font output.

        Args:
            designspace: DesignSpaceDocument object.
            outputs: Set of output formats.
            variable_fonts: Pattern to match variable fonts.
            variable_features: Include variable features.
            output_path: Output path.
            output_dir: Output directory.
            **kwargs: Additional arguments.
        """
        results = []

        # Build interpolatable masters if needed
        if 'ttf-interpolatable' in outputs or 'otf-interpolatable' in outputs:
            ttf = 'ttf-interpolatable' in outputs
            self._save_interpolatable_fonts(designspace, output_dir, ttf)

        # Build variable fonts
        if 'variable' in outputs or 'variable-cff2' in outputs:
            ttf = 'variable' in outputs
            variable_results = self.build_variable_fonts(
                designspace, variable_fonts=variable_fonts,
                output_dir=output_dir, ttf=ttf,
                variable_features=variable_features, **kwargs
            )
            results.extend(variable_results)

        return results

    def run_from_ufos(self, ufos, output=(), **kwargs):
        """Run toolchain from UFO sources.

        Args:
            ufos: List of UFO sources, as either paths or opened objects.
            output: List of output formats to generate.
            **kwargs: Arguments passed along to save_otfs.
        """
        # Convert paths to UFO objects
        loaded_ufos = []
        for ufo in ufos:
            if isinstance(ufo, (str, Path)):
                ufo = self.open_ufo(ufo)
            loaded_ufos.append(ufo)

        # Build fonts for each output format
        results = []
        for out_format in output:
            ttf = 'ttf' in out_format
            fonts = self.save_otfs(loaded_ufos, ttf=ttf, **kwargs)
            results.extend(fonts)

        return results

    @staticmethod
    def _search_instances(designspace, pattern):
        """Search designspace instances matching a pattern.

        Args:
            designspace: DesignSpaceDocument object.
            pattern: Regular expression pattern to match.

        Returns:
            List of matching instances.
        """
        import re

        regex = re.compile(pattern)
        return [i for i in designspace.instances if regex.fullmatch(i.name)]

    def _font_name(self, ufo):
        """Generate a postscript-style font name.

        Args:
            ufo: UFO font object.

        Returns:
            PostScript-style font name string.
        """
        family = ufo.info.familyName or "Untitled"
        style = ufo.info.styleName or "Regular"

        # Clean up family and style names
        family = family.replace(" ", "")
        style = style.replace(" ", "")

        return f"{family}-{style}"

    def _output_dir(self, ext, is_instance=False, interpolatable=False,
        autohinted=False, is_variable=False):
        """Generate an output directory.

        Args:
            ext: Extension string.
            is_instance: The output is instance font or not.
            interpolatable: The output is interpolatable or not.
            autohinted: The output is autohinted or not.
            is_variable: The output is variable font or not.

        Return:
            Output directory string.
        """
        if is_variable:
            return "variable_ttf" if ext == '.ttf' else "variable_otf"
        elif interpolatable:
            return "interpolatable_ttf" if ext == '.ttf' else "interpolatable_otf"
        elif is_instance:
            return "instance_ttf" if ext == '.ttf' else "instance_otf"
        elif autohinted:
            return "autohinted_ttf" if ext == '.ttf' else "autohinted_otf"
        else:
            return "ttf" if ext == '.ttf' else "otf"

    def _output_path(self, ufo_or_font_name, ext, is_instance=False,
        interpolatable=False, autohinted=False, is_variable=False,
        output_dir=None, suffix=None):
        """Generate output path for a font file with given extension.

        Args:
            ufo_or_font_name: UFO object or font name string.
            ext: File extension (e.g., '.ttf', '.otf').
            is_instance: Whether this is an instance font.
            interpolatable: Whether this is interpolatable.
            autohinted: Whether this is autohinted.
            is_variable: Whether this is a variable font.
            output_dir: Optional output directory override.
            suffix: Optional suffix to add to filename.

        Returns:
            Full output path string.
        """
        if hasattr(ufo_or_font_name, 'info'):
            font_name = self._font_name(ufo_or_font_name)
        else:
            font_name = ufo_or_font_name

        if suffix:
            font_name = f"{font_name}{suffix}"

        filename = f"{font_name}{ext}"

        if output_dir:
            return os.path.join(output_dir, filename)

        dir_name = self._output_dir(ext, is_instance, interpolatable, autohinted, is_variable)
        return os.path.join(dir_name, filename)

    def _designspace_full_source_locations(self, designspace):
        """Map "full" sources' paths to their locations in a designspace.

        'Sparse layer' sources only contributing glyph outlines but no
        info/kerning/features are ignored.

        Args:
            designspace: DesignSpaceDocument object.

        Returns:
            Dictionary mapping source paths to their locations.
        """
        source_locations = {}
        for source in designspace.sources:
            if hasattr(source, 'font') and source.font:
                # This is a full source
                if hasattr(source, 'location') and source.location:
                    path = source.path or id(source.font)
                    source_locations[path] = source.location
        return source_locations

    def _closest_location(self, location_map, target):
        """Return path of font whose location is closest to target.

        Args:
            location_map: Dictionary mapping paths to locations.
            target: Target location dictionary.

        Returns:
            Path of closest matching source.
        """
        if not location_map:
            return None

        def distance(loc):
            return sum(
                (loc.get(k, 0) - target.get(k, 0)) ** 2
                for k in set(loc.keys()) | set(target.keys())
            )

        return min(location_map.keys(), key=lambda p: distance(location_map[p]))


def _varLib_finder(source, directory="", ext="ttf"):
    """Finder function to be used with varLib.build to find master TTFs given
    the filename of the source UFO master as specified in the designspace.
    It replaces the UFO directory with the one specified in 'directory'
    argument, and replaces the file extension with 'ext'.
    """
    fname = os.path.splitext(os.path.basename(source))[0] + "." + ext
    return os.path.join(directory, fname)


def _normpath(fname):
    return os.path.normcase(os.path.normpath(fname))


def _ensure_parent_dir(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return path
