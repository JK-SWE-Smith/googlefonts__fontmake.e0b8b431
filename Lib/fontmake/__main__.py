# Copyright 2015 Google Inc. All Rights Reserved.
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

import logging
import os
import sys
from argparse import SUPPRESS, ArgumentParser, FileType
from collections import namedtuple
from contextlib import contextmanager
from textwrap import dedent

from fontTools.misc.loggingTools import configLogger
from ufo2ft import CFFOptimization
from ufo2ft.featureWriters import loadFeatureWriterFromString
from ufo2ft.filters import loadFilterFromString

from fontmake import __version__
from fontmake.errors import FontmakeError
from fontmake.font_project import INTERPOLATABLE_OUTPUTS, CurveConversion, FontProject


def _loadPlugins(parser, specs, from_string_func, parser_error_message):
    plugins = []
    seen_ellipsis = False
    for s in specs:
        if s == "None":
            # magic value that means "don't write any features or don't apply
            # any filters!"
            return []
        elif s == "...":
            if seen_ellipsis:
                parser.error(
                    parser_error_message.format(
                        "ValueError", "'...' can only be provided once"
                    )
                )
            seen_ellipsis = True
            plugins.append(...)
            continue

        try:
            plugins.append(from_string_func(s))
        except Exception as e:
            parser.error(parser_error_message.format(type(e).__name__, e))
    return plugins


def _loadFeatureWriters(parser, specs):
    return _loadPlugins(
        parser,
        specs,
        loadFeatureWriterFromString,
        "Failed to load --feature-writer:\n  {}: {}",
    )


def _loadFilters(parser, specs):
    return _loadPlugins(
        parser, specs, loadFilterFromString, "Failed to load --filter:\n  {}: {}"
    )


def exclude_args(parser, args, excluded_args, target, positive=True):
    """Delete options that are not appropriate for a following code path; exit
    with an error if excluded options were passed in by the user.

    argparse generates a namespace with all options it knows, but not every
    attribute should be passed to all code paths (i.e. options about
    interpolation should not reach `run_from_ufos()`). This function can be run
    before entering a particular code path to clean up the kwargs passed to it.

    Exit with an error message if the user actually passed the options in.
    """
    msg = '"%s" option invalid for %s'
    for argname in excluded_args:
        if argname not in args:
            continue
        if bool(args[argname]) is positive:
            optname = "--{}{}".format(
                "" if positive else "no-", argname.replace("_", "-")
            )
            parser.error(msg % (optname, target))
        del args[argname]


_ParsedInputs = namedtuple(
    "_ParsedInputs",
    [
        "glyphs_path",
        "ufo_paths",
        "designspace_path",
        "format_name",
    ],
)


def parse_mutually_exclusive_inputs(parser, args):
    glyphs_path = args.pop("glyphs_path")
    ufo_paths = args.pop("ufo_paths") or []
    designspace_path = args.pop("mm_designspace")
    posargs = args.pop("posargs")

    # assert input -flags are already mutually exclusive via argparse
    assert sum(bool(p) for p in (glyphs_path, ufo_paths, designspace_path)) <= 1

    input_flag = (
        "g" if glyphs_path else "m" if designspace_path else "u" if ufo_paths else None
    )
    if input_flag and posargs:
        parser.error(
            f"argument -{input_flag} not allowed with positional input args: "
            f"{' '.join(posargs)}"
        )

    for filename in posargs:
        if filename.endswith(".glyphs") or filename.endswith(".glyphspackage"):
            if glyphs_path:
                parser.error("Only one *.glyphs source file is allowed")
            glyphs_path = filename
        elif filename.endswith(".designspace"):
            if designspace_path:
                parser.error("Only one *.designspace source file is allowed")
            designspace_path = filename
        elif filename.endswith((".ufo", ".ufoz", ".ufo.json")):
            ufo_paths.append(filename)
        else:
            parser.error(f"Unknown input file extension: {filename!r}")

    count = sum(bool(p) for p in (glyphs_path, ufo_paths, designspace_path))
    if count == 0:
        parser.error("No input files specified")
    elif count > 1:
        parser.error(f"Expected 1, got {count} different types of inputs files")

    for filename in [glyphs_path] + [designspace_path] + ufo_paths:
        if filename is not None and not os.path.exists(filename):
            parser.error(f"{filename} not found")

    format_name = (
        "Glyphs" if glyphs_path else "designspace" if designspace_path else "UFO"
    ) + " source"

    return _ParsedInputs(
        glyphs_path,
        ufo_paths,
        designspace_path,
        format_name,
    )


@contextmanager
def _make_tempdirs(parser, args):
    output = args["output"]
    tempdirs = []
    for dirname in ("master_dir", "instance_dir"):
        if args.get(dirname) == "{tmp}":
            if "ufo" in output:
                parser.error(
                    "Can't use temporary %s directory with 'ufo' output"
                    % dirname.replace("_dir", "")
                )
            import tempfile

            td = args[dirname] = tempfile.mkdtemp(prefix=dirname + "_")
            tempdirs.append(td)

    yield tempdirs

    if tempdirs:
        import shutil

        for td in tempdirs:
            shutil.rmtree(td)


def _configure_logging(level=None, timing=False):
    fmt = "%(levelname)s:%(name)s:%(message)s"
    if level is not None:
        # NOTE: configuring the root logger with basicConfig should be done only once,
        # preferably from inside main(); calling subsequent times has no effect.
        logging.basicConfig(level=level, format=fmt)
    # fontTools.subset's logger is too chatty, we set it to WARNING
    logging.getLogger("fontTools.subset").setLevel(logging.WARNING)
    if timing:
        # timing-related DEBUG messages get a separate configuration so we
        # can enable them without needing to lower the global verbosity level
        configLogger(logger="fontmake.timer", level=logging.DEBUG, format=fmt)
        configLogger(logger="ufo2ft.timer", level=logging.DEBUG, format=fmt)


def main(args=None):
    """Compile fonts from UFO, Glyphs, or designspace sources."""
    # Import here to avoid circular imports
    from io import BytesIO

    parser = ArgumentParser(
        description=__doc__, formatter_class=ArgumentDefaultsHelpFormatter
    )

    parser.add_argument(
        "--version", action="version", version="%(prog)s " + __version__
    )

    input_group = parser.add_mutually_exclusive_group()
    input_group.add_argument(
        "-g",
        "--glyphs-path",
        metavar="FILE",
        help="Path to .glyphs file.",
    )
    input_group.add_argument(
        "-u",
        "--ufo-paths",
        metavar="FILE",
        nargs="+",
        help="Path to UFO directories.",
    )
    input_group.add_argument(
        "-m",
        "--mm-designspace",
        metavar="FILE",
        help="Path to .designspace file.",
    )

    parser.add_argument(
        "posargs",
        nargs="*",
        help="Any additional positional arguments (input files).",
    )

    output_group = parser.add_mutually_exclusive_group(required=True)
    output_group.add_argument(
        "-o",
        "--output",
        dest="output",
        metavar="FORMAT",
        choices=("ttf", "otf", "ufo", "ufoz"),
        help="Output format.",
    )
    output_group.add_argument(
        "--ttf",
        action="store_const",
        const="ttf",
        dest="output",
        help="Output TrueType fonts.",
    )
    output_group.add_argument(
        "--otf",
        action="store_const",
        const="otf",
        dest="output",
        help="Output OpenType (CFF) fonts.",
    )
    output_group.add_argument(
        "--ufo",
        action="store_const",
        const="ufo",
        dest="output",
        help="Output UFO format.",
    )

    parser.add_argument(
        "-i",
        "--interpolate",
        action="store_true",
        help="Interpolate masters to instances.",
    )
    parser.add_argument(
        "--interpolate-binary-layout",
        action="store_true",
        help="Interpolate binary layout tables (GDEF, GPOS, GSUB).",
    )
    parser.add_argument(
        "--interpolate-layout",
        action="store_true",
        help="Interpolate layout tables (GDEF, GPOS, GSUB) only.",
    )

    parser.add_argument(
        "--feature-writer",
        action="append",
        default=[],
        dest="feature_writers",
        metavar="WRITER",
        help="Add feature writer to use. Use '...' to use default writers, "
        "'None' to disable all. Can be specified multiple times.",
    )
    parser.add_argument(
        "--filter",
        action="append",
        default=[],
        dest="filters",
        metavar="FILTER",
        help="Add filter to use. Use '...' to use default filters, "
        "'None' to disable all. Can be specified multiple times.",
    )

    parser.add_argument(
        "--output-path",
        metavar="PATH",
        help="Output directory for compiled fonts.",
    )

    parser.add_argument(
        "--master-dir",
        metavar="PATH",
        help="Directory for masters (if using temporary directory). "
        "Use '{tmp}' to create a temporary directory.",
    )
    parser.add_argument(
        "--instance-dir",
        metavar="PATH",
        help="Directory for instances (if using temporary directory). "
        "Use '{tmp}' to create a temporary directory.",
    )

    parser.add_argument(
        "--flatten-components",
        action="store_true",
        help="Flatten components in the output glyphs.",
    )
    parser.add_argument(
        "--flatten-components-max-depth",
        type=int,
        default=2,
        help="Maximum depth of flattening components.",
    )

    parser.add_argument(
        "--reverse-direction",
        action="store_true",
        help="Reverse glyph direction (useful for AAT).",
    )

    parser.add_argument(
        "--conversion-error",
        type=float,
        default=None,
        help="Maximum error allowed when converting curves to quadratic.",
    )
    parser.add_argument(
        "--decimal-precision",
        type=int,
        default=None,
        help="Maximum decimal precision for coordinates.",
    )
    parser.add_argument(
        "--flatten-bezier",
        action="store_true",
        help="Flatten bezier curves when converting to quadratic.",
    )
    parser.add_argument(
        "--preserve-glyph-names",
        action="store_true",
        help="Preserve glyph names in the compiled font.",
    )

    parser.add_argument(
        "--optimize-cff",
        type=int,
        default=CFFOptimization.DEFAULT,
        choices=(0, 1, 2),
        help="CFF table optimization level.",
    )

    parser.add_argument(
        "--subroutinize",
        action="store_true",
        help="Subroutinize CFF charstrings.",
    )

    parser.add_argument(
        "--autohint",
        action="store_true",
        help="Run ttfautohint on the compiled TTFs.",
    )

    parser.add_argument(
        "--autohint-options",
        metavar="OPTIONS",
        default="",
        help="Options to pass to ttfautohint. "
        "See ttfautohint --help for available options.",
    )

    parser.add_argument(
        "--decompose-contours",
        action="store_true",
        help="Decompose compound glyphs into contours.",
    )

    parser.add_argument(
        "--default-layer-name",
        metavar="NAME",
        help="Name of the default layer in the output UFO. "
        "Only applies when outputting UFO format.",
    )

    parser.add_argument(
        "--family-name",
        metavar="NAME",
        help="Override family name in the output.",
    )

    parser.add_argument(
        "--style-name",
        metavar="NAME",
        help="Override style name in the output.",
    )

    parser.add_argument(
        "--debug-features",
        action="store_true",
        help="Keep debug features in the compiled font.",
    )

    parser.add_argument(
        "--write-skipexportglyphs",
        action="store_true",
        help="Write skipexportglyphs in the compiled font.",
    )

    parser.add_argument(
        "--notdef-glyph",
        metavar="GLYPH",
        help="Glyph name to use for .notdef. "
        "Only applies when outputting UFO format.",
    )

    parser.add_argument(
        "--notdef-outline",
        metavar="GLYPH",
        help="Glyph name to use for .notdef outline. "
        "Only applies when outputting UFO format.",
    )

    parser.add_argument(
        "--glyph-name-prefix",
        metavar="PREFIX",
        help="Prefix to add to all glyph names.",
    )

    parser.add_argument(
        "--generate-gdef",
        action="store_true",
        help="Generate GDEF table automatically.",
    )

    parser.add_argument(
        "--generate-gpos",
        action="store_true",
        help="Generate GPOS table automatically.",
    )

    parser.add_argument(
        "--generate-guards",
        action="store_true",
        help="Generate guard points automatically.",
    )

    parser.add_argument(
        "--mti-features",
        metavar="FILE",
        help="Read MTI features from FILE.",
        type=FileType("rb"),
    )

    parser.add_argument(
        "--use-prod-names",
        action="store_true",
        help="Use production glyph names from the source.",
    )

    parser.add_argument(
        "--verbose",
        "-v",
        action="count",
        default=0,
        help="Increase output verbosity.",
    )

    parser.add_argument(
        "--timing",
        action="store_true",
        help="Print timing information.",
    )

    parsed_args = parser.parse_args(args)

    # Build kwargs for FontProject methods
    kwargs = {
        "output": parsed_args.output,
        "feature_writers": _loadFeatureWriters(
            parser, parsed_args.feature_writers
        ),
        "filters": _loadFilters(parser, parsed_args.filters),
    }

    # Handle output path
    if parsed_args.output_path:
        kwargs["output_path"] = parsed_args.output_path

    # Handle interpolation options
    if parsed_args.interpolate:
        kwargs["interpolate"] = True
    if parsed_args.interpolate_binary_layout:
        kwargs["interpolate_binary_layout"] = True
    if parsed_args.interpolate_layout:
        kwargs["interpolate_layout"] = True

    # Handle curve conversion options
    curve_conversion = {}
    if parsed_args.conversion_error is not None:
        curve_conversion["conversion_error"] = parsed_args.conversion_error
    if parsed_args.decimal_precision is not None:
        curve_conversion["decimal_precision"] = parsed_args.decimal_precision
    if parsed_args.flatten_bezier:
        curve_conversion["flatten_bezier"] = True
    if curve_conversion:
        kwargs["curve_conversion"] = CurveConversion(**curve_conversion)

    # Handle other options
    if parsed_args.flatten_components:
        kwargs["flatten_components"] = True
        kwargs["flatten_components_max_depth"] = parsed_args.flatten_components_max_depth

    if parsed_args.reverse_direction:
        kwargs["reverse_direction"] = True

    if parsed_args.preserve_glyph_names:
        kwargs["preserve_glyph_names"] = True

    if parsed_args.optimize_cff:
        kwargs["optimize_cff"] = parsed_args.optimize_cff

    if parsed_args.subroutinize:
        kwargs["subroutinize"] = True

    if parsed_args.autohint:
        kwargs["autohint"] = True
        if parsed_args.autohint_options:
            kwargs["autohint_options"] = parsed_args.autohint_options

    if parsed_args.decompose_contours:
        kwargs["decompose_contours"] = True

    if parsed_args.default_layer_name:
        kwargs["default_layer_name"] = parsed_args.default_layer_name

    if parsed_args.family_name:
        kwargs["family_name"] = parsed_args.family_name

    if parsed_args.style_name:
        kwargs["style_name"] = parsed_args.style_name

    if parsed_args.debug_features:
        kwargs["debug_features"] = True

    if parsed_args.write_skipexportglyphs:
        kwargs["write_skipexportglyphs"] = True

    if parsed_args.notdef_glyph:
        kwargs["notdef_glyph"] = parsed_args.notdef_glyph

    if parsed_args.notdef_outline:
        kwargs["notdef_outline"] = parsed_args.notdef_outline

    if parsed_args.glyph_name_prefix:
        kwargs["glyph_name_prefix"] = parsed_args.glyph_name_prefix

    if parsed_args.generate_gdef:
        kwargs["generate_gdef"] = True

    if parsed_args.generate_gpos:
        kwargs["generate_gpos"] = True

    if parsed_args.generate_guards:
        kwargs["generate_guards"] = True

    if parsed_args.mti_features:
        kwargs["mti_features"] = parsed_args.mti_features

    if parsed_args.use_prod_names:
        kwargs["use_prod_names"] = True

    # Configure logging
    log_level = logging.WARNING - (parsed_args.verbose * 10)
    if log_level < 0:
        log_level = 0
    _configure_logging(level=log_level, timing=parsed_args.timing)

    # Parse inputs
    args_dict = vars(parsed_args)
    inputs = parse_mutually_exclusive_inputs(parser, args_dict)

    # Handle temporary directories
    with _make_tempdirs(parser, args_dict) as tempdirs:
        # Update kwargs with any modified args
        kwargs.update(args_dict)

        project = FontProject()

        # Call the appropriate method based on input type
        if inputs.glyphs_path:
            exclude_args(
                parser,
                kwargs,
                ["interpolate", "interpolate_binary_layout", "interpolate_layout"],
                "Glyphs source",
            )
            if inputs.format_name.startswith("UFO"):
                project.run_from_glyphs(
                    inputs.glyphs_path,
                    outputs=(kwargs["output"],),
                    **kwargs,
                )
            else:
                project.run_from_glyphs(
                    inputs.glyphs_path,
                    outputs=(kwargs["output"],),
                    **kwargs,
                )
        elif inputs.designspace_path:
            if kwargs["output"] in INTERPOLATABLE_OUTPUTS:
                if not kwargs.get("interpolate") and not kwargs.get(
                    "interpolate_binary_layout"
                ):
                    kwargs["interpolate"] = True
            project.run_from_designspace(
                inputs.designspace_path,
                outputs=(kwargs["output"],),
                **kwargs,
            )
        elif inputs.ufo_paths:
            exclude_args(
                parser,
                kwargs,
                ["interpolate", "interpolate_binary_layout", "interpolate_layout"],
                "UFO source",
            )
            if len(inputs.ufo_paths) == 1:
                project.run_from_ufos(
                    inputs.ufo_paths,
                    outputs=(kwargs["output"],),
                    **kwargs,
                )
            else:
                project.run_from_ufos(
                    inputs.ufo_paths,
                    outputs=(kwargs["output"],),
                    **kwargs,
                )


if __name__ == "__main__":
    sys.exit(main())
